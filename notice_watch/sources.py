from collections.abc import Callable
from dataclasses import dataclass, replace
import re
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, Tag


MGU = "https://www.mgu.ac.in"
CDOE = "https://cdoe.mgu.ac.in"


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    layout: str


SOURCES = (
    Source("MGU exams", f"{MGU}/exam-category/exam-notifications/", "exam"),
    Source("MGU notifications", f"{MGU}/orders-notifications-category/notifications/", "order"),
    Source("MGU circulars", f"{MGU}/orders-notifications-category/circulars/", "order"),
    Source("MGU practicals", f"{MGU}/exam-category/time-table-for-practicals/", "exam"),
    Source("CDOE exams", f"{CDOE}/exam-notifications/", "cdoe"),
    Source("CDOE student bulletins", f"{CDOE}/newsevents/", "news"),
    Source("CDOE results", f"{CDOE}/result-notifications/", "cdoe"),
    Source("MGU FYUGP/BCA results", f"{MGU}/examinations/results/mgu-ugp-honours/", "results"),
    Source("MGU CBCSS results", f"{MGU}/examinations/results/cbcss2013-admissions/", "flat-results"),
    Source("MGU theory timetables", f"{MGU}/exam-category/time-table-for-theory-examinations/", "exam"),
    Source("MGU viva and project timetables", f"{MGU}/exam-category/time-table-for-project-evaluationviva-voce/", "exam"),
    Source("MGU exam university orders", f"{MGU}/orders-notifications-category/exams/", "order"),
    Source("MGU announcements", f"{MGU}/orders-notifications-category/announcements/", "order"),
    Source("MGU academic calendar", f"{MGU}/infodesk/calendar/academic/", "linked-list"),
)


@dataclass(frozen=True)
class Notice:
    title: str
    page: str
    pdf: str = ""
    permalink: str = ""
    context: str = ""

    @property
    def link(self) -> str:
        return self.pdf or self.page


class SourceError(ValueError):
    pass


def clean(text: str) -> str:
    return " ".join(text.split())


def official_link(base: str, href: str) -> str:
    if not href.strip() or re.search(r"\s", href.strip()):
        return ""
    url = urljoin(base, href.strip())
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme in {"https", "http"} and (
        host == "mgu.ac.in" or host.endswith(".mgu.ac.in")
    ) and parts.netloc.lower() == host:
        return url
    return ""


def is_pdf(url: str) -> bool:
    return unquote(urlsplit(url).path).lower().endswith(".pdf")


def canonical_link(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    query = urlencode(sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not re.fullmatch(r"x\d+|utm_.*", key, re.I)
    ))
    path = urlsplit(url).path.rstrip("/")
    path = re.sub(r"%[a-fA-F0-9]{2}", lambda match: match[0].upper(), path)
    return urlunsplit(("https", host, path, query, ""))


def links(tag: Tag, base: str) -> list[str]:
    return [
        url for a in tag.select("a[href]")
        if (url := official_link(base, a["href"]))
    ]


def archive_notice(row: Tag, page: str) -> Notice | None:
    anchor = row.select_one("p > a.read-more, p > a[href]")
    heading = row.select_one("h3")
    context = heading.get_text(" ", strip=True) if heading else ""
    summary = row.find("p", recursive=False)
    title = clean(summary.get_text(" ", strip=True)) if summary else ""
    title = title or clean(context)
    if not title:
        return None
    target = official_link(page, anchor.get("href", "")) if anchor else ""
    pdf = target if is_pdf(target) else next((url for url in links(row, page) if is_pdf(url)), "")
    permalink = target if target and not is_pdf(target) else ""
    return Notice(title, permalink or page, pdf, permalink, context)


def linked_list_item(item: Tag, page: str) -> Notice | None:
    title = clean(item.get_text(" ", strip=True))
    if not title:
        return None
    targets = links(item, page)
    pdf = next((url for url in targets if is_pdf(url)), "")
    permalink = next((url for url in targets if not is_pdf(url)), "")
    return Notice(title, permalink or page, pdf, permalink)


def result_notices(row: Tag, page: str) -> list[Notice]:
    # Result lists can gain follow-up PDFs after publication.
    sublists = row.find_all(["ul", "ol"])
    for sublist in sublists:
        sublist.extract()
    title = clean(row.get_text(" ", strip=True))
    if not title:
        return []
    pdf = next((url for url in links(row, page) if is_pdf(url)), "")
    attachments = []
    for item in (item for sublist in sublists for item in sublist.find_all("li", recursive=False)):
        label = clean(item.get_text(" ", strip=True))
        target = next((url for url in links(item, page) if is_pdf(url)), "")
        if not target or target == pdf:
            continue
        if not pdf and re.search(r"\bresult\b", label, re.I):
            pdf = target
        else:
            attachments.append(Notice(f"{title} — {label}", page, target))
    return [Notice(title, page, pdf), *attachments]


def flat_result_notice(row: Tag, page: str) -> Notice | None:
    pdf = next((url for url in links(row, page) if is_pdf(url)), "")
    for anchor in row.select("a[href]"):
        if re.search(r"\b(?:PRN|register number)\b", anchor.get_text(" ", strip=True), re.I):
            anchor.extract()
    title = clean(row.get_text(" ", strip=True)).rstrip(" -:—–")
    return Notice(title, page, pdf) if title else None


def news_notice(row: Tag, page: str) -> Notice | None:
    heading = row.select_one("h5")
    if heading is None or not (title := clean(heading.get_text(" ", strip=True))):
        return None
    targets = links(row, page)
    pdf = next((url for url in targets if is_pdf(url)), "")
    permalink = next((url for url in targets if not is_pdf(url)), "")
    return Notice(title, permalink or page, pdf, permalink)


def parse_page(source: Source, html: str, page: str) -> tuple[list[Notice], str]:
    soup = BeautifulSoup(html, "html.parser")
    selectors = {
        "exam": "div.exam-nbx",
        "order": "div.order-listing",
        "cdoe": ".sub-page-content-area > :is(ul, ol) > li",
        "news": ".blog-info",
        "results": ".inner-cnt-area > :is(ul, ol) > li",
        "flat-results": ".inner-cnt-area > :is(p, ul > li, ol > li)",
        "linked-list": ".inner-cnt-area > :is(ul, ol) > li",
    }
    notices = []
    for row in soup.select(selectors[source.layout]):
        if source.layout == "results":
            notices.extend(result_notices(row, page))
            continue
        parser = {
            "exam": archive_notice,
            "order": archive_notice,
            "cdoe": linked_list_item,
            "news": news_notice,
            "flat-results": flat_result_notice,
            "linked-list": linked_list_item,
        }[source.layout]
        if notice := parser(row, page):
            notices.append(notice)
    if not notices:
        raise SourceError("no notice rows found; the official page may have changed layout")
    next_anchor = soup.select_one(".pagination a.next[href]") if source.layout in {"exam", "order"} else None
    next_page = official_link(page, next_anchor["href"]) if next_anchor else ""
    return notices, next_page


def fetch_html(url: str, timeout: int) -> str:
    request = Request(url, headers={"User-Agent": "mgu-notice-watch/1.0", "Accept": "text/html"})
    with urlopen(request, timeout=timeout) as response:
        if not official_link(url, response.url) or response.headers.get_content_type() != "text/html":
            raise SourceError("unexpected response from the official notice page")
        data = response.read(4_000_001)
        if len(data) > 4_000_000:
            raise SourceError("notice page exceeds the response size limit")
        return data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")


def read_source(
    source: Source, fetch: Callable[[str], str], archive_pages: int,
) -> list[Notice]:
    page = source.url
    visited = set()
    notices = []
    while page and page not in visited and len(visited) < archive_pages:
        visited.add(page)
        rows, page = parse_page(source, fetch(page), page)
        notices.extend(rows)
    if source.layout == "news":
        notices = [with_news_pdf(notice, fetch) for notice in notices]
    return notices


def with_news_pdf(notice: Notice, fetch: Callable[[str], str]) -> Notice:
    if notice.pdf or not notice.permalink:
        return notice
    try:
        soup = BeautifulSoup(fetch(notice.permalink), "html.parser")
    except (OSError, ValueError):
        return notice
    article = soup.select_one(".sub-page-content-area")
    if article:
        pdf = next((url for url in links(article, notice.permalink) if is_pdf(url)), "")
        if pdf:
            return replace(notice, pdf=pdf)
    return notice
