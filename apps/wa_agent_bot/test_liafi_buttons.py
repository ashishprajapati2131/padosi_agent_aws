"""LIAFI on the official WhatsApp API: menus as buttons / lists, the registration form, text fallback."""

import json
import unittest
from unittest.mock import MagicMock, patch

from django.test import RequestFactory

from apps.wa_agent_bot.services import liafi_flow, message_sender
from apps.wa_agent_bot import test_liafi

FORM_REPLY = "full_name: Ramesh Patel\nemail: ramesh@example.com\nbranch_code: VJA-01"


class LiafiButtonTests(unittest.TestCase):
    # Same mocked session and settings, without re-running those tests.
    setUp = test_liafi.LiafiFlowTests.setUp
    say = test_liafi.LiafiFlowTests.say

    def test_welcome_has_three_reply_buttons_that_answer_like_typed_numbers(self):
        reply = self.say("LIAFI")
        self.assertIn(
            "1️⃣ 🚀 Register Now", reply
        )  # the text fallback keeps the numbered menu
        buttons = reply.interactive["action"]["buttons"]
        self.assertEqual([b["reply"]["id"] for b in buttons], ["menu:1", "menu:2", "menu:4"])
        body = reply.interactive["body"]["text"]  # the buttons replace the numbered menu
        self.assertIn("LIAFI General Council Meeting", body)
        self.assertNotIn("Register Now", body)
        self.assertNotIn("Reply 1", body)
        self.assertTrue(all(len(b["reply"]["title"]) <= 20 for b in buttons))

    def test_language_menu_is_a_list_of_eight(self):
        self.say("LIAFI")
        reply = self.say("2")
        self.assertEqual(reply.interactive["type"], "list")
        rows = reply.interactive["action"]["sections"][0]["rows"]
        self.assertEqual(len(rows), 8)
        self.assertNotIn("1. English", reply.interactive["body"]["text"])
        self.assertIn("1. English", reply)  # typed menu kept for numbers without buttons
        self.assertEqual(rows[2], {"id": "lang:3", "title": "ગુજરાતી"})

    def test_register_without_a_form_asks_the_name_in_chat(self):
        self.say("LIAFI")
        reply = self.say("1")
        self.assertIsNone(getattr(reply, "interactive", None))
        self.assertEqual(self.session.session_context["liafi_step"], "name")

    def test_register_with_a_form_sends_it_and_keeps_typed_questions_as_fallback(self):
        self.values[liafi_flow.SETTING_FORM_FLOW_ID] = "1234567890"
        self.say("LIAFI")
        reply = self.say("1")
        params = reply.interactive["action"]["parameters"]
        self.assertEqual(reply.interactive["type"], "flow")
        self.assertEqual(params["flow_id"], "1234567890")
        self.assertEqual(params["flow_action_payload"], {"screen": "SCREEN_A"})
        self.assertIn(liafi_flow._t("en", "askName"), reply)

    @patch("apps.wa_agent_bot.services.payment_service.create_plan_payment_link")
    @patch("apps.agents.models.Agent.objects")
    def test_submitted_form_registers_in_one_go(self, agents, create_link):
        agents.filter.return_value.exclude.return_value.exists.return_value = False
        agents.filter.return_value.exclude.return_value.count.return_value = 0
        agent = MagicMock(
            fullname="Ramesh Patel",
            registration_draft={},
            state_code="ap",
            agent_slug="ramesh-patel",
        )

        def fake_create(session, plan_key):
            session.registration_data["payment_link"] = "https://rzp.io/l/abc"
            return {
                "success": True,
                "agent": agent,
                "payment_link": "https://rzp.io/l/abc",
            }

        create_link.side_effect = fake_create
        self.say("LIAFI")
        self.say("1")
        reply = self.say(FORM_REPLY)
        self.assertEqual(self.session.session_context["liafi_step"], "profile")
        self.assertEqual(self.session.registration_data["fullname"], "Ramesh Patel")
        self.assertEqual(self.session.registration_data["email"], "ramesh@example.com")
        self.assertEqual(agent.registration_draft["liafi"]["branch_code"], "VJA-01")
        self.assertIn("ramesh-patel", reply)
        self.assertIn(
            "https://rzp.io/l/abc", reply
        )  # payment link in the same message, no extra tap
        self.assertEqual(
            len(reply.interactive["action"]["sections"][0]["rows"]), 4
        )  # profile menu

        # Old welcome message, "Change Language": the language list, not profile option 2 (app).
        reply = self.say("menu:2")
        self.assertEqual(reply.interactive["type"], "list")
        self.assertEqual(self.session.session_context["liafi_step"], "lang")
        # Gujarati: back on the profile menu in Gujarati, registration not restarted.
        reply = self.say("lang:3")
        self.assertEqual(self.session.session_context["liafi_step"], "profile")
        self.assertIn(liafi_flow._t("gu", "profileButtons")[0], reply)
        self.assertIn("https://rzp.io/l/abc", reply)
        # Old "Register Now": shows the profile menu again, nothing new is created.
        self.say("menu:1")
        self.assertEqual(create_link.call_count, 1)
        self.assertEqual(self.session.session_context["liafi_step"], "profile")
        # A button of the current menu and its typed number do the same.
        self.assertEqual(self.say("profile:3"), self.say("3"))

    @patch("apps.agents.models.Agent.objects")
    def test_bad_email_in_the_form_is_asked_again_in_chat(self, agents):
        agents.filter.return_value.exclude.return_value.exists.return_value = False
        self.say("LIAFI")
        self.say("1")
        reply = self.say(FORM_REPLY.replace("ramesh@example.com", "not-an-email"))
        self.assertEqual(reply, liafi_flow._t("en", "emailRetry"))
        self.assertEqual(self.session.session_context["liafi_step"], "email")
        self.assertEqual(self.session.registration_data["fullname"], "Ramesh Patel")


class SenderFallbackTests(unittest.TestCase):
    def setUp(self):
        cfg = patch.object(
            message_sender,
            "_get_config",
            return_value={
                "base_url": "https://wa.example",
                "session_id": "s1",
                "api_key": "k",
            },
        )
        cfg.start()
        self.addCleanup(cfg.stop)
        log = patch.object(message_sender, "_log_outbound")
        log.start()
        self.addCleanup(log.stop)

    @patch.object(message_sender.requests, "post")
    def test_buttons_go_to_send_interactive(self, post):
        post.return_value = MagicMock(status_code=201, text="{}", json=lambda: {})
        reply = message_sender.with_choices("Pick", [("1", "A"), ("2", "B")])
        self.assertTrue(
            message_sender.send_text_message("919876543210", reply)["success"]
        )
        self.assertEqual(post.call_count, 1)
        self.assertTrue(
            post.call_args[0][0].endswith("/api/sessions/s1/messages/send-interactive")
        )
        self.assertEqual(post.call_args[1]["json"]["interactive"]["type"], "button")

    @patch.object(message_sender.requests, "post")
    def test_number_without_buttons_gets_the_text(self, post):
        post.side_effect = [
            MagicMock(status_code=400, text="official Cloud API only"),
            MagicMock(status_code=201, text="{}", json=lambda: {}),
        ]
        reply = message_sender.with_choices("Pick\n1 A\n2 B", [("1", "A"), ("2", "B")])
        self.assertTrue(
            message_sender.send_text_message("919876543210", reply)["success"]
        )
        self.assertTrue(post.call_args[0][0].endswith("/send-text"))
        self.assertEqual(post.call_args[1]["json"]["text"], "Pick\n1 A\n2 B")

    def test_long_body_stays_plain_text(self):
        text = "x" * (message_sender.INTERACTIVE_BODY_MAX + 1)
        self.assertIsNone(
            getattr(
                message_sender.with_choices(text, [("1", "A")]), "interactive", None
            )
        )


class CreateFormTests(unittest.TestCase):
    def setUp(self):
        # No form on OpenWA yet, unless a test says otherwise.
        get = patch(
            "requests.get", return_value=MagicMock(status_code=200, json=lambda: [])
        )
        self.get = get.start()
        self.addCleanup(get.stop)

    @patch("apps.home.models.site_setting.SiteSetting.set_value")
    @patch("requests.put")
    @patch("requests.post")
    @patch(
        "apps.wa_agent_bot.services.openwa_admin_service.get_openwa_config",
        return_value={
            "base_url": "https://wa.example",
            "session_id": "s1",
            "api_key": "k",
        },
    )
    def test_reuses_the_form_already_on_openwa(self, _cfg, post, put, set_value):
        """Meta refuses a second flow with the same name, so a draft left by an earlier try is published."""
        self.get.return_value = MagicMock(
            status_code=200,
            json=lambda: [
                {
                    "id": "form-0",
                    "name": liafi_flow.FORM_NAME,
                    "status": "draft",
                    "metaFlowId": "555",
                }
            ],
        )
        post.return_value = MagicMock(
            status_code=201,
            text="{}",
            json=lambda: {"published": True, "metaFlowId": "555"},
        )
        ok, message = liafi_flow.create_registration_form()
        self.assertTrue(ok, message)
        self.assertEqual(post.call_count, 1)  # publish only, no new form
        self.assertTrue(
            post.call_args[0][0].endswith("/api/whatsapp-forms/form-0/publish")
        )
        self.assertEqual(
            put.call_args[1]["json"], {"definition": liafi_flow.FORM_DEFINITION}
        )
        set_value.assert_called_once_with(
            liafi_flow.SETTING_FORM_FLOW_ID, "555", group="whatsapp"
        )

    @patch("apps.home.models.site_setting.SiteSetting.set_value")
    @patch("requests.post")
    @patch(
        "apps.wa_agent_bot.services.openwa_admin_service.get_openwa_config",
        return_value={
            "base_url": "https://wa.example",
            "session_id": "s1",
            "api_key": "k",
        },
    )
    def test_creates_publishes_and_saves_the_flow_id(self, _cfg, post, set_value):
        post.side_effect = [
            MagicMock(status_code=201, text="{}", json=lambda: {"id": "form-1"}),
            MagicMock(
                status_code=201,
                text="{}",
                json=lambda: {"published": True, "metaFlowId": "998877"},
            ),
        ]
        ok, message = liafi_flow.create_registration_form()
        self.assertTrue(ok, message)
        self.assertEqual(
            post.call_args_list[0][1]["json"]["definition"], liafi_flow.FORM_DEFINITION
        )
        self.assertTrue(
            post.call_args_list[1][0][0].endswith("/api/whatsapp-forms/form-1/publish")
        )
        set_value.assert_called_once_with(
            liafi_flow.SETTING_FORM_FLOW_ID, "998877", group="whatsapp"
        )

    @patch("apps.home.models.site_setting.SiteSetting.set_value")
    @patch("requests.post")
    @patch(
        "apps.wa_agent_bot.services.openwa_admin_service.get_openwa_config",
        return_value={
            "base_url": "https://wa.example",
            "session_id": "s1",
            "api_key": "k",
        },
    )
    def test_meta_rejection_is_reported_and_nothing_saved(self, _cfg, post, set_value):
        post.side_effect = [
            MagicMock(status_code=201, text="{}", json=lambda: {"id": "form-1"}),
            MagicMock(
                status_code=200,
                text="{}",
                json=lambda: {"published": False, "errors": ["Bad label"]},
            ),
        ]
        ok, message = liafi_flow.create_registration_form()
        self.assertFalse(ok)
        self.assertIn("Bad label", message)
        set_value.assert_not_called()

    def test_hub_rejects_a_non_numeric_flow_id(self):
        from apps.admin_panel.views import wa_bot_admin

        req = RequestFactory().post(
            "/admin/whatsapp/save-liafi/",
            data=json.dumps({"form_flow_id": "abc"}),
            content_type="application/json",
        )
        req.session = {}
        with patch.object(wa_bot_admin, "_get_admin_from_session", return_value=1):
            resp = (
                wa_bot_admin.wa_bot_save_liafi.__wrapped__(req)
                if hasattr(wa_bot_admin.wa_bot_save_liafi, "__wrapped__")
                else wa_bot_admin.wa_bot_save_liafi(req)
            )
        self.assertIn("Flow", json.loads(resp.content)["error"])


class ContactCardTests(unittest.TestCase):
    """Contact Us: optional Hub picture, then Sales and Support as contact cards."""

    setUp = test_liafi.LiafiFlowTests.setUp

    def tap_contact_us(self):
        self.session.phone_number = "919800000077"  # not the simulator's number
        with patch.object(message_sender, "send_contact_message", return_value={"success": True}) as card, \
                patch.object(message_sender, "send_image_message", return_value={"success": True}) as image:
            test_liafi.LiafiFlowTests.say(self, "LIAFI")
            reply = test_liafi.LiafiFlowTests.say(self, "menu:3")
        return reply, card, image

    def test_cards_for_sales_and_support_and_numbers_still_in_the_text(self):
        reply, card, image = self.tap_contact_us()
        self.assertEqual([c[0][1:3] for c in card.call_args_list],
                         [("PadosiAgent Sales", liafi_flow.DEFAULT_SALES),
                          ("PadosiAgent Support", liafi_flow.DEFAULT_SUPPORT)])
        image.assert_not_called()  # no picture set in the Hub
        self.assertIn(liafi_flow.DEFAULT_SALES, reply)

    def test_hub_picture_goes_first(self):
        self.values[liafi_flow.SETTING_CONTACT_IMAGE] = "https://example.com/card.jpg"
        _, card, image = self.tap_contact_us()
        self.assertEqual(image.call_args[0][1], "https://example.com/card.jpg")
        self.assertEqual(card.call_count, 2)

    def test_simulator_sends_nothing(self):
        with patch.object(message_sender, "send_contact_message") as card:
            test_liafi.LiafiFlowTests.say(self, "LIAFI")  # setUp's phone is the simulator's
            test_liafi.LiafiFlowTests.say(self, "menu:3")
        card.assert_not_called()

    @patch.object(message_sender, "_log_outbound")
    @patch.object(message_sender, "_get_config",
                  return_value={"base_url": "https://wa.example", "session_id": "s1", "api_key": "k"})
    @patch.object(message_sender.requests, "post")
    def test_card_request(self, post, _cfg, log):
        post.return_value = MagicMock(status_code=201, text="{}")
        result = message_sender.send_contact_message("919800000077", "PadosiAgent Sales", "+91 9898555837")
        self.assertTrue(result["success"])
        self.assertTrue(post.call_args[0][0].endswith("/api/sessions/s1/messages/send-contact"))
        self.assertEqual(post.call_args[1]["json"], {"chatId": "919800000077@c.us",
                                                     "contactName": "PadosiAgent Sales",
                                                     "contactNumber": "+91 9898555837"})
        self.assertIn("[Contact card]", log.call_args[0][1])


class KeepButtonsTests(unittest.TestCase):
    """Messages put together from parts keep their buttons; a refused list is shown in diagnostics."""

    def test_intro_keeps_the_list(self):
        menu = message_sender.with_choices("Pick\n1️⃣ A\n2️⃣ B\n3️⃣ C\n4️⃣ D", [("p:1", "A"), ("p:2", "B"), ("p:3", "C"), ("p:4", "D")])
        reply = message_sender.with_intro("⏳ Not complete yet", menu)
        self.assertEqual(reply.interactive["type"], "list")
        self.assertTrue(reply.interactive["body"]["text"].startswith("⏳ Not complete yet\n\nPick"))
        self.assertIn("1️⃣ A", reply)  # the plain-text version keeps the numbers

    def test_reminder_at_the_profile_step_is_a_list(self):
        session = MagicMock(phone_number="919800000088", registration_data={"liafi": {"language": "gu"},
                            "payment_link": "https://rzp.io/x"}, session_context={"liafi_step": "profile"})
        with patch("apps.home.models.site_setting.SiteSetting.get_value", side_effect=lambda k, d=None: d):
            reply = liafi_flow.reminder_text(session)
        self.assertEqual(reply.interactive["type"], "list")
        self.assertEqual(len(reply.interactive["action"]["sections"][0]["rows"]), 4)
        self.assertNotIn("1️⃣", reply.interactive["body"]["text"])

    @patch.object(message_sender, "_log_outbound")
    @patch.object(message_sender, "_send", return_value={"success": True})
    @patch.object(message_sender, "_send_interactive", return_value={"success": False, "error": "HTTP 400 — bad row"})
    def test_refused_buttons_show_in_diagnostics(self, _interactive, _send, _log):
        from apps.wa_agent_bot.services import webhook_trace

        with patch.object(webhook_trace, "record") as record:
            message_sender.send_text_message("919800000088", message_sender.with_choices("Pick", [("1", "A")]))
        self.assertEqual(record.call_args[0][0], webhook_trace.BUTTONS_FAILED)
        self.assertIn("bad row", record.call_args[0][1])


class WelcomeImageTests(unittest.TestCase):
    """The first LIAFI message can carry a picture uploaded in the Hub."""

    setUp = test_liafi.LiafiFlowTests.setUp
    say = test_liafi.LiafiFlowTests.say

    def test_picture_above_the_welcome_buttons(self):
        self.values[liafi_flow.SETTING_WELCOME_IMAGE] = "https://padosiagent.com/media/wa_bot/liafi/w.jpg"
        reply = self.say("LIAFI")
        self.assertEqual(reply.interactive["header"],
                         {"type": "image", "image": {"link": "https://padosiagent.com/media/wa_bot/liafi/w.jpg"}})
        self.assertEqual(len(reply.interactive["action"]["buttons"]), 3)
        self.assertNotIn("header", self.say("hello").interactive)  # only on the first message

    def test_no_picture_set_means_text_and_buttons_only(self):
        self.assertNotIn("header", self.say("LIAFI").interactive)

    @patch.object(message_sender, "_log_outbound")
    @patch.object(message_sender, "send_image_message", return_value={"success": True})
    @patch.object(message_sender, "_send", return_value={"success": True})
    @patch.object(message_sender, "_send_interactive", return_value={"success": False, "error": "no buttons here"})
    def test_without_buttons_the_picture_goes_first(self, _interactive, send_text, send_image, _log):
        reply = message_sender.with_choices("Hello", [("menu:1", "A")], image="https://x/w.jpg")
        message_sender.send_text_message("919800000099", reply)
        self.assertEqual(send_image.call_args[0][:2], ("919800000099", "https://x/w.jpg"))
        send_text.assert_called_once()


def _png():
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 4)).save(out, "PNG")
    return out.getvalue()


class WelcomeImageUploadTests(unittest.TestCase):
    PNG = _png()

    def _post(self, data, old="", reachable=True):
        import shutil
        import tempfile

        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import override_settings

        from apps.admin_panel.views import wa_bot_admin

        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        req = RequestFactory().post("/admin/whatsapp/liafi-welcome-image/", data)
        req.session = {}
        req._messages = FallbackStorage(req)
        with override_settings(MEDIA_ROOT=media), \
                patch.object(wa_bot_admin, "_get_admin_from_session", return_value=1), \
                patch.object(wa_bot_admin, "_log_admin_action"), \
                patch.object(wa_bot_admin.SiteSetting, "set_value") as set_value, \
                patch.object(liafi_flow, "_setting", return_value=old), \
                patch.object(wa_bot_admin, "_public_image_reachable", return_value=reachable), \
                patch("django.core.files.storage.default_storage.delete") as delete, \
                patch("apps.wa_agent_bot.services.site_url.bot_site_url", return_value="https://padosiagent.com"):
            response = wa_bot_admin.wa_bot_liafi_welcome_image(req)
        self.deleted = [c.args[0] for c in delete.call_args_list]
        return response, set_value, [str(m) for m in req._messages]

    def test_png_is_saved_with_a_public_link(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        response, set_value, notes = self._post({"welcome_image": SimpleUploadedFile("w.png", self.PNG)})
        self.assertEqual(response.status_code, 302)
        key, url = set_value.call_args[0][:2]
        self.assertEqual(key, liafi_flow.SETTING_WELCOME_IMAGE)
        self.assertRegex(url, r"^https://padosiagent\.com/media/wa_bot/liafi/welcome_\d+\.png$")

    def test_a_non_image_is_refused(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        _, set_value, notes = self._post({"welcome_image": SimpleUploadedFile("w.png", b"<script>x</script>")})
        set_value.assert_not_called()
        self.assertIn("JPG or PNG", notes[-1])

    def test_remove_clears_it(self):
        _, set_value, _ = self._post({"remove": "1"})
        self.assertEqual(set_value.call_args[0][:2], (liafi_flow.SETTING_WELCOME_IMAGE, ""))

    def test_a_png_header_that_does_not_decode_is_refused(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        fake = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        _, set_value, notes = self._post({"welcome_image": SimpleUploadedFile("w.png", fake)})
        set_value.assert_not_called()
        self.assertIn("JPG or PNG", notes[-1])

    def test_replacing_or_removing_deletes_only_our_old_file(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        old = "https://padosiagent.com/media/wa_bot/liafi/welcome_1.png"
        self._post({"welcome_image": SimpleUploadedFile("w.png", self.PNG)}, old=old)
        self.assertEqual(self.deleted, ["wa_bot/liafi/welcome_1.png"])
        self._post({"remove": "1"}, old=old)
        self.assertEqual(self.deleted, ["wa_bot/liafi/welcome_1.png"])
        self._post({"remove": "1"}, old="https://padosiagent.com/media/agents/photo.png")
        self.assertEqual(self.deleted, [])

    def test_unreachable_picture_warns_but_saves(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        _, set_value, notes = self._post({"welcome_image": SimpleUploadedFile("w.png", self.PNG)}, reachable=False)
        set_value.assert_called_once()
        self.assertIn("drops the whole first message", notes[-1])


class MissionMdrtTests(unittest.TestCase):
    """Welcome buttons: Register Now / Change Language / Mission MDRT 2027; Contact Us on reminders."""

    setUp = test_liafi.LiafiFlowTests.setUp
    say = test_liafi.LiafiFlowTests.say
    LINK = "https://padosiagent.com/LIC/MissionMDRT2027"  # bot_site_url() + the page path

    def test_mdrt_takes_contact_us_place_on_the_welcome(self):
        buttons = self.say("LIAFI").interactive["action"]["buttons"]
        self.assertEqual([b["reply"]["id"] for b in buttons], ["menu:1", "menu:2", "menu:4"])
        self.assertEqual(buttons[2]["reply"]["title"], "🏆 Mission MDRT 2027")

    def test_tap_or_type_3_sends_the_text_and_link(self):
        self.say("LIAFI")
        self.assertIn(self.LINK, self.say("menu:4"))
        self.assertIn(self.LINK, self.say("3"))  # plain-text welcome: 3 = Mission MDRT 2027
        self.assertEqual(self.session.session_context["liafi_step"], "menu")

    def test_contact_us_on_an_older_welcome_still_sends_contacts(self):
        self.say("LIAFI")
        self.assertIn(liafi_flow.DEFAULT_SALES, self.say("menu:3"))

    def test_mdrt_button_mid_registration_keeps_the_step(self):
        self.say("LIAFI")
        self.say("menu:1")
        self.assertIn(self.LINK, self.say("menu:4"))
        self.assertEqual(self.session.session_context["liafi_step"], "name")

    def test_admin_edit_is_used(self):
        self.values["wa_message_templates"] = {"liafi_mdrt": "Join MDRT: https://padosiagent.com/x"}
        self.say("LIAFI")
        self.assertEqual(self.say("menu:4"), "Join MDRT: https://padosiagent.com/x")

    def test_link_follows_the_site_url_and_old_literal_admin_copies_still_get_tagged(self):
        with patch("apps.wa_agent_bot.services.site_url.bot_site_url", return_value="https://stage.example.com"):
            self.say("LIAFI")
            self.assertIn("https://stage.example.com/LIC/MissionMDRT2027", self.say("menu:4"))
        self.values["wa_message_templates"] = {"liafi_mdrt": "Go https://www.padosiagent.com/LIC/MissionMDRT2027"}
        self.assertIn("https://www.padosiagent.com/LIC/MissionMDRT2027?r=", self.say("menu:4"))

    def test_unknown_welcome_button_gets_the_normal_reply(self):
        self.say("LIAFI")
        self.assertIn("Register Now", self.say("menu:9"))
        self.session.session_context = {"liafi_step": "lang"}
        self.assertTrue(self.say("menu:9"))

    def test_reminder_builds_only_the_prompt_it_sends(self):
        self.session.session_context = {"liafi_step": "name"}
        with patch.object(liafi_flow, "_plan_menu") as plan_menu, \
                patch.object(liafi_flow, "_profile_menu") as profile_menu:
            reply = liafi_flow.reminder_text(self.session)
        plan_menu.assert_not_called()
        profile_menu.assert_not_called()
        self.assertIn(liafi_flow._t("en", "askName"), reply)

    def test_reminders_carry_a_contact_us_button(self):
        for step in ("menu", "name", "email", "branch"):
            self.session.session_context = {"liafi_step": step}
            reply = liafi_flow.reminder_text(self.session)
            ids = [b["reply"]["id"] for b in reply.interactive["action"]["buttons"]]
            self.assertIn("menu:3", ids, step)


class StartKeywordTests(unittest.TestCase):
    """Hub → LIAFI panel → Start keywords. Mocked, never saved: parallel tests share the setting cache."""

    def test_default_is_liafi(self):
        with patch("apps.home.models.site_setting.SiteSetting.get_value", side_effect=lambda k, d=None: d):
            self.assertEqual(liafi_flow.start_keywords(), ["liafi"])

    def test_configured_words_start_the_flow_alone(self):
        values = {liafi_flow.SETTING_START_KEYWORDS: "Padosi 2026, LIAFI"}
        with patch("apps.home.models.site_setting.SiteSetting.get_value",
                   side_effect=lambda k, d=None: values.get(k, d)):
            self.assertEqual(liafi_flow.start_keywords(), ["padosi 2026", "liafi"])
            for text in ("padosi 2026", " padosi   2026! ", "liafi!", "LIAFI".lower()):
                self.assertTrue(liafi_flow.is_liafi_command(text), text)
            for text in ("liafi-vja-02", "name.liafi@gmail.com", "padosi", "2026"):
                self.assertFalse(liafi_flow.is_liafi_command(text), text)
            self.assertTrue(liafi_flow.wants_liafi("hi padosi 2026"))
            self.assertFalse(liafi_flow.wants_liafi("hello there"))

    def test_hub_refuses_bot_commands_and_bot_flow_words(self):
        from django.contrib.messages.storage.fallback import FallbackStorage

        from apps.admin_panel.views import wa_bot_admin

        def save(words, flows=()):
            req = RequestFactory().post("/admin/whatsapp/save-liafi/", data=json.dumps({"start_keywords": words}),
                                        content_type="application/json")
            req.session = {}
            req._messages = FallbackStorage(req)
            flow = MagicMock(is_active=True, keyword_list=lambda: list(flows))
            flow.name = "Survey"
            with patch.object(wa_bot_admin, "_get_admin_from_session", return_value=1), \
                    patch.object(wa_bot_admin, "_log_admin_action"), \
                    patch.object(wa_bot_admin.SiteSetting, "set_value") as set_value, \
                    patch("apps.wa_agent_bot.models.BotFlow.objects.filter", return_value=[flow]):
                body = json.loads(wa_bot_admin.wa_bot_save_liafi(req).content)
            return body, set_value

        body, _ = save("register, liafi")
        self.assertIn("already a bot command", body["error"])
        body, _ = save("mdrt", flows=["mdrt"])
        self.assertIn('Bot Flow "Survey"', body["error"])
        body, _ = save("  ")
        self.assertIn("at least one", body["error"])
        body, set_value = save("Padosi 2026,  LIAFI ")
        self.assertTrue(body["success"], body)
        set_value.assert_any_call(liafi_flow.SETTING_START_KEYWORDS, "padosi 2026, liafi", group="whatsapp")
