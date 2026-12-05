from contextlib import closing
import io
import json
import re
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import URLError

from notice_watch.__main__ import DEFAULT_FILTER, check_whatsapp, filter_matches, main, sender, snapshots
from notice_watch.delivery import DeliveryError
from notice_watch.discord import CDOE_AVATAR, MGU_AVATAR, STATUS_PROFILE, Discord
from notice_watch.sources import Notice, Source, SourceError, parse_page, read_source
from notice_watch.state import SCHEMA, State, drain
from notice_watch.waha import TEST_MESSAGE, Waha


MGU = "https://www.mgu.ac.in"
CDOE = "https://cdoe.mgu.ac.in"
PAGE = f"{MGU}/exam-category/exam-notifications/"
EXAMS = Source("exams", PAGE, "exam")
EXAM_HTML = """
<nav><a href="/unrelated.pdf">Menu shortcut</a></nav>
<div class="exam-nbx">
  <h3>2026 — SCHEDULE OF PRACTICAL EXAMINATION</h3>
  <span>5 - December - 2026</span>
  <p><a class="read-more" href="/uploads/lab.pdf?x123">Semester V BCA lab schedule</a></p>
</div>
<div class="pagination"><a class="next page-numbers" href="list/2/">Next</a></div>
"""


class ParserTests(unittest.TestCase):
    def test_archive_pagination_and_context(self):
        pages = {
            PAGE: EXAM_HTML,
            PAGE + "list/2/": '<div class="exam-nbx"><h3>Plain title</h3></div>',
        }
        first, second = read_source(EXAMS, pages.__getitem__, 2)
        self.assertEqual(first.title, "Semester V BCA lab schedule")
        self.assertEqual(first.pdf, f"{MGU}/uploads/lab.pdf?x123")
        self.assertIn("PRACTICAL", first.context)
        self.assertEqual(second.link, PAGE + "list/2/")

    def test_notice_page_is_fallback(self):
        source = Source("circulars", MGU, "order")
        html = '<div class="order-listing"><p><a class="read-more" href="/bulletin/">Campus bulletin</a></p></div>'
        notices, _ = parse_page(source, html, source.url)
        self.assertEqual(notices[0].link, f"{MGU}/bulletin/")

    def test_cdoe_rows_with_split_links_and_bad_hrefs(self):
        source = Source("cdoe exams", f"{CDOE}/exam-notifications/", "cdoe")
        html = """
            <div class="sub-page-content-area"><ul>
              <li><a href="/updated.pdf">German</a> <a href="/old.pdf">AEC</a>
              <a href="/updated.pdf">revised</a></li>
              <li><a href="http://bad host">Plain notice</a></li>
            </ul></div>
        """
        notices, _ = parse_page(source, html, source.url)
        self.assertEqual(notices[0].title, "German AEC revised")
        self.assertEqual(notices[0].link, f"{CDOE}/updated.pdf")
        self.assertEqual(notices[1].link, source.url)

    def test_result_attachment_is_preferred_and_followup_is_tracked(self):
        source = Source("results", f"{MGU}/results/", "results")
        html = """
            <div class="inner-cnt-area"><ul>
            <li>FYUGP Semester V results<ul>
               <li><a href="https://edp.mgu.ac.in/#/viewresult">View Results</a></li>
               <li><a href="/results-v.pdf">Download Result Notification</a></li>
               <li><a href="/scrutiny-v.pdf">Revaluation &amp; Scrutiny</a></li>
            </ul></li>
            <li>BCA Semester II results<ul>
              <li><a href="https://edp.mgu.ac.in/#/viewresult">View Results</a></li>
            </ul></li>
            </ul></div>
        """
        notices, _ = parse_page(source, html, source.url)
        self.assertEqual([notice.link for notice in notices], [
            f"{MGU}/results-v.pdf", f"{MGU}/scrutiny-v.pdf", source.url,
        ])
        self.assertIn("FYUGP Semester V results", notices[1].title)

    def test_academic_calendar_ignores_breadcrumbs(self):
        source = Source("MGU academic calendar", f"{MGU}/infodesk/calendar/academic/", "linked-list")
        html = """<div class="inner-cnt-area">
            <div><ul><li><a href="/">Home</a></li></ul></div>
            <ul><li><a href="/schedule.pdf">Revised MGU UGP academic schedule</a></li>
                <li><a href="semester-ii/">Semester II academic schedule</a></li></ul>
            </div>"""
        notices, _ = parse_page(source, html, source.url)
        self.assertEqual([notice.link for notice in notices], [f"{MGU}/schedule.pdf", source.url + "semester-ii/"])

    def test_legacy_results_ignore_the_generic_prn_portal_link(self):
        source = Source("legacy results", f"{MGU}/results/", "flat-results")
        html = """<div class="inner-cnt-area">
            <p><a href="/uploads/legacy.pdf">CBCSS BCA result</a>
            - <a href="https://projects.mgu.ac.in/results">PRN Wise Results</a></p>
            <p>BCA supplementary result - <a href="https://projects.mgu.ac.in/results">PRN Wise Results</a></p>
            </div>"""
        notices, _ = parse_page(source, html, source.url)
        self.assertEqual([notice.link for notice in notices], [f"{MGU}/uploads/legacy.pdf", source.url])
        self.assertEqual(notices[1].title, "BCA supplementary result")

    def test_cdoe_bulletin_reads_pdf_from_article(self):
        source = Source("news", f"{CDOE}/newsevents/", "news")
        article = f"{source.url}student-update/"
        pages = {
            source.url: '<div class="blog-info"><h5>Student update</h5><a href="student-update/">Read more</a></div>',
            article: '<div class="sub-page-content-area"><a href="/notice.pdf">Notice</a></div>',
        }
        self.assertEqual(read_source(source, pages.__getitem__, 1)[0].link, f"{CDOE}/notice.pdf")

    def test_empty_layout_fails_and_other_source_continues(self):
        with self.assertRaises(SourceError):
            parse_page(EXAMS, '<a href="/unrelated.pdf">menu</a>', PAGE)
        offline = Source("offline", f"{CDOE}/exam-notifications/", "cdoe")

        def fetch(url):
            if url == offline.url:
                raise URLError("test outage")
            return EXAM_HTML

        good, failures = snapshots((offline, EXAMS), fetch, 1)
        self.assertEqual(list(good), ["exams"])
        self.assertEqual(failures, 1)

    def test_default_filters(self):
        pattern = re.compile(DEFAULT_FILTER, re.I)
        for title in ["B.C.A results", "FY-UGP", "MGU – UGP", "Practicals", "AEC timetable in German"]:
            with self.subTest(title=title):
                self.assertTrue(filter_matches(pattern, Notice(title, PAGE)))
        self.assertFalse(filter_matches(pattern, Notice("French AEC", PAGE)))
        self.assertFalse(filter_matches(pattern, Notice("New German degree", PAGE)))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "notices.sqlite3"
        self.old = Notice("Old BCA exam", PAGE, f"{MGU}/old.pdf")
        self.new = Notice("New BCA exam", PAGE, f"{MGU}/new.pdf?x100")

    def test_baseline_per_source_and_restart(self):
        with closing(State(self.path)) as state:
            baselines, alerts = state.record({"one": [self.old]}, lambda n: True, ("whatsapp",), 100)
            self.assertEqual(baselines, [("one", 1)])
            self.assertEqual(alerts, [])
            self.assertIsNone(state.claim("whatsapp", 100))
        with closing(State(self.path)) as state:
            baselines, alerts = state.record(
                {"two": [self.new], "one": [self.new, self.old]}, lambda n: True, ("whatsapp",), 200,
            )
            self.assertEqual(baselines, [("two", 1)])
            self.assertEqual(alerts, [self.new])
            self.assertEqual(state.claim("whatsapp", 200)["pdf"], self.new.pdf)
            self.assertIsNone(state.claim("whatsapp", 200))

    def test_dedup_across_sources_and_cache_tokens(self):
        duplicate = Notice("Different archive title", PAGE, "http://mgu.ac.in/new.pdf?x987=#page=2")
        with closing(State(self.path)) as state:
            state.record({"one": [self.old], "two": [self.old]}, lambda n: True, ("whatsapp",), 100)
            _, alerts = state.record(
                {"one": [self.new, self.old], "two": [duplicate]}, lambda n: True, ("whatsapp",), 200,
            )
            self.assertEqual(len(alerts), 1)
            self.assertEqual(state.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 2)
            self.assertEqual(state.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 4)
            self.assertEqual(state.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)

    def test_added_timetable_panel_only_queues_new_notices_for_both_channels(self):
        theory = "MGU theory timetables"
        posted = Notice("I Semester FYUGP timetable", PAGE, f"{MGU}/i-sem.pdf?x123")
        duplicate = Notice("FYUGP I Semester schedule", PAGE, f"{MGU}/i-sem.pdf?x456")
        channels = ("whatsapp", "discord")
        with closing(State(self.path)) as state:
            state.record({"exams": [posted]}, lambda notice: True, channels, 100)
            _, baseline_alerts = state.record({theory: [duplicate, self.old]}, lambda notice: True, channels, 200)
            _, new_alerts = state.record({theory: [duplicate, self.old, self.new]}, lambda notice: True, channels, 300)
            self.assertEqual(baseline_alerts, [])
            self.assertEqual(new_alerts, [self.new])
            for channel in channels:
                self.assertEqual(state.claim(channel, 300)["pdf"], self.new.pdf)
                self.assertIsNone(state.claim(channel, 300))

    def test_notice_is_enriched_without_alerting_again(self):
        page = f"{CDOE}/newsevents/update/"
        bulletin = Notice("New details", page, permalink=page)
        updated = Notice("New details", page, f"{CDOE}/details.pdf", page)
        with closing(State(self.path)) as state:
            state.record({"news": [bulletin]}, lambda n: True, ("whatsapp",), 100)
            _, alerts = state.record({"news": [updated]}, lambda n: True, ("whatsapp",), 200)
            self.assertFalse(alerts)
            self.assertEqual(state.db.execute("SELECT pdf FROM notices").fetchone()[0], updated.pdf)

    def test_dry_run_and_unmatched_items_are_still_tracked(self):
        nonmatching = Notice("General office hours", PAGE, f"{MGU}/hours.pdf")
        with closing(State(self.path)) as state:
            state.record({"one": [self.old]}, lambda n: "BCA" in n.title, (), 100)
            _, alerts = state.record(
                {"one": [self.new, nonmatching]}, lambda n: "BCA" in n.title, (), 200,
            )
            self.assertEqual(alerts, [self.new])
            _, live_alerts = state.record({"one": [self.new, nonmatching]}, lambda n: True, ("whatsapp",), 300)
            self.assertEqual(live_alerts, [])
            self.assertEqual(state.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 3)
            self.assertIsNone(state.claim("whatsapp", 300))

    def test_failed_delivery_is_retried_after_restart_and_sent_once(self):
        delivered = []
        errors = []

        def fail(_message, _category):
            raise DeliveryError("mock WAHA unavailable")

        def log_failure(notice_id, delay, error):
            errors.append((notice_id, delay, str(error)))

        with closing(State(self.path)) as state:
            state.record({"one": [self.old]}, lambda n: True, ("whatsapp",), 100)
            state.record({"one": [self.new]}, lambda n: True, ("whatsapp",), 200)
            self.assertEqual(drain(state, "whatsapp", fail, log_failure, self.fail, lambda: 200), 1)
            self.assertEqual(errors[0][1], 60)
        with closing(State(self.path)) as state:
            self.assertIsNone(state.claim("whatsapp", 259))
            for now in (260, 1000):
                self.assertEqual(drain(state, "whatsapp", lambda message, _: delivered.append(message), log_failure, lambda _: None, lambda: now), 0)
            self.assertEqual(delivered, [self.new])

    def test_channel_retries_are_independent_and_keep_category(self):
        discord_posts = []

        def fail_whatsapp(_message, _category):
            raise DeliveryError("mock unlinked")

        with closing(State(self.path)) as state:
            state.record({"MGU exams": [self.old]}, lambda n: True, ("discord", "whatsapp"), 100)
            state.record({"MGU exams": [self.new]}, lambda n: True, ("discord", "whatsapp"), 200)
            self.assertEqual(
                drain(state, "whatsapp", fail_whatsapp, lambda *_: None, self.fail, lambda: 200), 1,
            )
            self.assertEqual(drain(
                state, "discord", lambda content, category: discord_posts.append((content, category)),
                self.fail, lambda _: None, lambda: 200,
            ), 0)
            self.assertEqual(discord_posts[0][1], "MGU exams")
            self.assertIsNone(state.claim("discord", 1000))
            self.assertIsNotNone(state.claim("whatsapp", 260))

    def test_unlinked_prompt_is_once_per_episode_and_survives_restart(self):
        with closing(State(self.path)) as state:
            state.record_whatsapp_health("default", "WORKING", 100)
            state.record_whatsapp_health("default", "SCAN_QR_CODE", 200)
            state.record_whatsapp_health("default", "FAILED", 201)
            prompt = state.claim("discord", 201)
            self.assertIn("Linked devices", prompt["body"])
            self.assertEqual(prompt["source"], "WhatsApp status")
            state.complete(prompt["id"])
        with closing(State(self.path)) as state:
            state.record_whatsapp_health("default", "SCAN_QR_CODE", 300)
            self.assertIsNone(state.claim("discord", 300))
            state.record_whatsapp_health("default", "WORKING", 400)
            state.record_whatsapp_health("default", "SCAN_QR_CODE", 500)
            self.assertIsNotNone(state.claim("discord", 500))

    def test_recovery_clears_unsent_prompt_and_network_error_does_not_create_one(self):
        with closing(State(self.path)) as state:
            with patch("notice_watch.__main__.time.time", return_value=100), self.assertLogs(
                "notice_watch", level="WARNING",
            ):
                waha = unittest.mock.Mock(session="default")
                waha.session_status.side_effect = DeliveryError("WAHA unreachable")
                self.assertEqual(check_whatsapp(state, waha), "UNREACHABLE")
            self.assertIsNone(state.claim("discord", 100))
            state.record_whatsapp_health("default", "SCAN_QR_CODE", 200)
            state.record_whatsapp_health("default", "WORKING", 201)
            self.assertIsNone(state.claim("discord", 202))
    def test_persistent_api_failure_stays_quiet_until_pairing_is_confirmed(self):
        with closing(State(self.path)) as state:
            state.record_whatsapp_health("default", "UNREACHABLE", 100)
            self.assertIsNone(state.claim("discord", 100))
        with closing(State(self.path)) as state:
            for status in ("UNREACHABLE", "STARTING", "FAILED", "STOPPED", "MISSING"):
                state.record_whatsapp_health("default", status, 200)
            self.assertIsNone(state.claim("discord", 200))
            state.record_whatsapp_health("default", "PASSKEY_REQUIRED", 300)
            prompt = state.claim("discord", 300)
            self.assertIn("WhatsApp pairing required", prompt["body"])
            state.complete(prompt["id"])

    def test_health_migration_clears_pending_legacy_alert_and_allows_confirmed_logout(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE whatsapp_health (session TEXT PRIMARY KEY, action_required INTEGER NOT NULL)")
            db.execute("INSERT INTO whatsapp_health VALUES ('default', 1)")
            db.executescript(SCHEMA)
            db.execute("""
                INSERT INTO deliveries (channel, source, body, next_attempt)
                VALUES ('discord', 'WhatsApp status', 'Legacy timeout alert', 100)
            """)
            db.commit()
        with closing(State(self.path)) as state:
            state.record_whatsapp_health("default", "FAILED", 100)
            self.assertIsNone(state.claim("discord", 100))
            state.record_whatsapp_health("default", "LOGGED_OUT", 200)
            self.assertIn("LOGGED_OUT", state.claim("discord", 200)["body"])


class DiscordTests(unittest.TestCase):
    def test_each_notice_uses_its_category_profile(self):
        overrides = {"CDOE exams": {"username": "CDOE Exam Desk"}}
        discord = Discord("https://discord.com/api/webhooks/123456/mock-token", 15, overrides)
        with patch("notice_watch.discord.request_json", return_value={"id": "mock"}) as request:
            discord.send(Notice("CDOE exam update", PAGE, f"{MGU}/exam.pdf"), "CDOE exams")
            discord.send(Notice("MGU circular", PAGE), "MGU circulars")
        cdoe, mgu = [call.args[0] for call in request.call_args_list]
        self.assertTrue(cdoe.full_url.endswith("?wait=true"))
        self.assertEqual(cdoe.get_method(), "POST")
        self.assertEqual(json.loads(cdoe.data), {
            "username": "CDOE Exam Desk", "avatar_url": CDOE_AVATAR, "allowed_mentions": {"parse": []},
            "embeds": [{
                "title": "CDOE exam update", "url": f"{MGU}/exam.pdf", "color": 0x168074,
                "footer": {"text": "Official PDF"},
            }],
        })
        mgu_payload = json.loads(mgu.data)
        self.assertEqual(mgu_payload["username"], "MGU circulars")
        self.assertEqual(mgu_payload["avatar_url"], MGU_AVATAR)
        self.assertEqual(mgu_payload["embeds"][0]["url"], PAGE)
        self.assertEqual(mgu_payload["embeds"][0]["footer"], {"text": "Official notice"})

    def test_only_status_alerts_mention_the_configured_user(self):
        user_id = "1234567890123456789"
        discord = Discord("https://discord.com/api/webhooks/123456/mock-token", 15,
                          status_mention_user_id=user_id)
        with patch("notice_watch.discord.request_json", return_value={"id": "mock"}) as request:
            discord.send("Relink the burner", STATUS_PROFILE)
            discord.send(Notice("BCA exam update", PAGE), "MGU exams")
        status, notice = [json.loads(call.args[0].data) for call in request.call_args_list]
        self.assertEqual(status["content"], f"<@{user_id}> Relink the burner")
        self.assertEqual(status["allowed_mentions"], {"parse": [], "users": [user_id]})
        self.assertEqual(notice["allowed_mentions"], {"parse": []})

    def test_long_notice_title_respects_discord_embed_limits(self):
        discord = Discord("https://discord.com/api/webhooks/123456/mock-token", 15)
        with patch("notice_watch.discord.request_json", return_value={"id": "mock"}) as request:
            discord.send(Notice("x" * 5000, PAGE), "MGU exams")
        embed = json.loads(request.call_args.args[0].data)["embeds"][0]
        self.assertEqual(len(embed["title"]), 256)
        self.assertEqual(len(embed["description"]), 4096)

    def test_discord_test_uses_the_selected_profile_in_dry_run(self):
        with patch.dict("os.environ", {"DRY_RUN": "true"}), \
                patch("sys.argv", ["notice_watch", "test-discord", "--send", "--category", "CDOE exams"]), \
                patch("notice_watch.__main__.discord_sender") as sender:
            self.assertEqual(main(), 0)
        message, category = sender.return_value.send.call_args.args
        self.assertIn("[TEST]", message)
        self.assertEqual(category, "CDOE exams")


class WahaTests(unittest.TestCase):
    def test_waha_uses_group_payload_and_api_key(self):
        waha = Waha("http://waha:3000", "mock-key", "default", "123456@g.us", 15)
        with patch("notice_watch.delivery.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"id":"mock-message-id"}')
            waha.send(TEST_MESSAGE)
            request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://waha:3000/api/sendText")
        self.assertEqual(request.get_header("X-api-key"), "mock-key")
        self.assertEqual(json.loads(request.data), {
            "chatId": "123456@g.us", "session": "default", "text": TEST_MESSAGE, "linkPreview": False,
        })

    def test_whatsapp_formats_bold_headline_and_labels_the_link(self):
        waha = Waha("http://waha:3000", "mock-key", "default", "123456@newsletter", 15)
        with patch("notice_watch.waha.request_json", return_value={"id": "mock"}) as request:
            waha.send(Notice("BCA practical dates", PAGE, f"{MGU}/dates.pdf"), "MGU practicals")
            waha.send(Notice("Open notice", PAGE), "MGU exams")
        with_pdf, without_pdf = [json.loads(call.args[0].data) for call in request.call_args_list]
        self.assertEqual(with_pdf["text"], f"*BCA practical dates*\n\nMGU practicals · Official PDF\n{MGU}/dates.pdf")
        self.assertEqual(without_pdf["text"], f"*Open notice*\n\nMGU exams · Official notice\n{PAGE}")
        self.assertFalse(with_pdf["linkPreview"])

    def test_test_command_sends_once_through_mock_in_dry_run(self):
        with patch.dict("os.environ", {"DRY_RUN": "true"}), \
                patch("sys.argv", ["notice_watch", "test-message", "--send"]), \
                patch("notice_watch.__main__.sender") as sender:
            self.assertEqual(main(), 0)
            sender.return_value.send.assert_called_once_with(TEST_MESSAGE)

    def test_session_status_does_not_send(self):
        waha = Waha("http://waha:3000", "mock-key", "default", "123456@g.us", 15)
        with patch("notice_watch.waha.request_json", return_value={"status": "SCAN_QR_CODE"}) as request:
            self.assertEqual(waha.session_status(), "SCAN_QR_CODE")
        req = request.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.full_url, "http://waha:3000/api/sessions/default")

    def test_failed_session_requires_explicit_logout_evidence(self):
        waha = Waha("http://waha:3000", "mock-key", "default", "123456@g.us", 15)
        for event, expected in (("TemporaryBan", "FAILED"), ("LoggedOut", "LOGGED_OUT")):
            with self.subTest(event=event), patch("notice_watch.waha.request_json", return_value={
                "status": "FAILED", "data": {"reason": {"event": event}},
            }):
                self.assertEqual(waha.session_status(), expected)

    def test_waha_direct_and_channel_destinations(self):
        for chat_id in ("919876543210@c.us", "123456@lid", "123456@newsletter"):
            with self.subTest(chat_id=chat_id), patch(
                "notice_watch.waha.request_json", return_value={"id": "mock"},
            ) as mocked:
                Waha("http://waha:3000", "mock-key", "default", chat_id, 15).send(TEST_MESSAGE)
                self.assertEqual(json.loads(mocked.call_args.args[0].data)["chatId"], chat_id)

    def test_new_destination_takes_precedence_and_old_group_setting_still_works(self):
        with patch.dict("os.environ", {
            "WAHA_API_KEY": "mock-key", "WHATSAPP_GROUP_ID": "123456-42@g.us",
        }, clear=True):
            self.assertEqual(sender().chat_id, "123456-42@g.us")
            with patch.dict("os.environ", {"WHATSAPP_CHAT_ID": "919876543210@c.us"}):
                self.assertEqual(sender().chat_id, "919876543210@c.us")

    def test_invalid_destination_and_failed_response(self):
        for chat_id in ("+919876543210", "status@broadcast", "https://whatsapp.com/channel/example"):
            with self.subTest(chat_id=chat_id), self.assertRaises(ValueError):
                Waha("http://waha:3000", "mock-key", "default", chat_id, 15)
        waha = Waha("http://waha:3000", "mock-key", "default", "123456@g.us", 15)
        with patch("notice_watch.delivery.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{}')
            with self.assertRaises(DeliveryError):
                waha.send(TEST_MESSAGE)


if __name__ == "__main__":
    unittest.main()
