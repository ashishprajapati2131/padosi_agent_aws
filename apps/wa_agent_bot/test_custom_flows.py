"""Admin-built flows (Bot Flows): keyword start, buttons, questions, conditions, answers, and that the
coded bot (LIAFI, registration commands) is never taken over."""

from unittest.mock import patch

from django.test import TestCase

from apps.home.models.site_setting import SiteSetting
from apps.wa_agent_bot.models import BotFlow, BotFlowResponse, BotFlowStep, WaBotSession
from apps.wa_agent_bot.services import custom_flows
from apps.wa_agent_bot.services.state_machine import process_message


def make_flow(active=True):
    flow = BotFlow.objects.create(
        name="MDRT survey",
        keywords="mdrt, Survey",
        is_active=active,
        start_step="welcome",
    )
    BotFlowStep.objects.create(
        flow=flow,
        key="welcome",
        position=1,
        text="Hello {phone}! Are you an LIC agent?",
        options=[
            {"label": "Yes", "next": "name"},
            {"label": "No", "next": "bye"},
            {"label": "Website", "next": "", "link": "https://padosiagent.com"},
        ],
        save_as="is_agent",
    )
    BotFlowStep.objects.create(
        flow=flow,
        key="name",
        kind="question",
        position=2,
        text="Your name?",
        save_as="name",
        next_step="years",
    )
    BotFlowStep.objects.create(
        flow=flow,
        key="years",
        kind="question",
        position=3,
        text="Years as agent?",
        validation="number",
        save_as="years",
        next_step="check",
    )
    BotFlowStep.objects.create(
        flow=flow,
        key="check",
        kind="condition",
        position=4,
        condition={
            "var": "years",
            "op": "greater",
            "value": "5",
            "then": "senior",
            "else": "junior",
        },
    )
    BotFlowStep.objects.create(
        flow=flow, key="senior", position=5, text="Great {name}, MDRT is close!"
    )
    BotFlowStep.objects.create(
        flow=flow, key="junior", position=6, text="Welcome {name}, let's grow together."
    )
    BotFlowStep.objects.create(flow=flow, key="bye", position=7, text="Thank you!")
    return flow


class CustomFlowTests(TestCase):
    def setUp(self):
        SiteSetting.flush_cache()
        self.addCleanup(SiteSetting.flush_cache)
        self.flow = make_flow()
        self.session = WaBotSession.objects.create(phone_number="919800000123")

    def say(self, text):
        self.session.refresh_from_db()
        return process_message(self.session, text)

    def test_keyword_buttons_questions_condition_and_answers(self):
        reply = self.say("MDRT")
        self.assertIn("Hello 919800000123!", reply)
        self.assertEqual(
            [b["reply"]["id"] for b in reply.interactive["action"]["buttons"]],
            ["flowopt:1", "flowopt:2", "flowopt:3"],
        )
        self.assertEqual(self.say("flowopt:1"), "Your name?")
        self.assertEqual(self.say("Ramesh"), "Years as agent?")
        self.assertIn("Please send a number", self.say("many"))
        self.assertEqual(self.say("8"), "Great Ramesh, MDRT is close!")
        response = BotFlowResponse.objects.get(
            flow=self.flow, phone_number="919800000123"
        )
        self.assertEqual(
            response.answers, {"is_agent": "Yes", "name": "Ramesh", "years": "8"}
        )
        self.assertTrue(response.completed)
        self.session.refresh_from_db()
        self.assertNotIn(custom_flows.CTX, self.session.session_context)

    def test_typed_number_label_and_other_branch(self):
        self.say("survey")
        self.assertEqual(self.say("no"), "Thank you!")  # choice by its label
        self.say("mdrt")
        self.say("1")  # choice by number
        self.say("Asha")
        self.assertEqual(self.say("2"), "Welcome Asha, let's grow together.")

    def test_link_choice_sends_the_link(self):
        self.say("mdrt")
        self.assertEqual(self.say("3"), "https://padosiagent.com")

    def test_unknown_reply_shows_the_choices_again(self):
        self.say("mdrt")
        self.assertIn("Are you an LIC agent?", self.say("maybe"))

    def test_liafi_and_bot_commands_always_win(self):
        self.say("mdrt")
        with patch(
            "apps.wa_agent_bot.services.liafi_flow.start", return_value="LIAFI WELCOME"
        ) as start:
            self.assertEqual(self.say("LIAFI"), "LIAFI WELCOME")
        start.assert_called_once()
        self.session.refresh_from_db()
        self.assertNotIn(custom_flows.CTX, self.session.session_context)

    def test_liafi_progress_is_kept(self):
        self.session.session_context = {"liafi_step": "branch"}
        self.session.save()
        self.say("mdrt")
        self.say("2")
        self.session.refresh_from_db()
        self.assertEqual(self.session.session_context, {"liafi_step": "branch"})

    def test_inactive_flow_and_other_text_are_ignored(self):
        self.flow.is_active = False
        self.flow.save()
        self.assertIsNone(custom_flows.handle(self.session, "mdrt", "mdrt"))
        self.assertIsNone(
            custom_flows.handle(self.session, "hello there", "hello there")
        )

    def test_problems_list(self):
        self.assertEqual(custom_flows.problems(self.flow), [])
        bad = BotFlow.objects.create(
            name="Bad", keywords="liafi, mdrt", start_step="nope"
        )
        BotFlowStep.objects.create(flow=bad, key="a", text="", next_step="missing")
        issues = " | ".join(custom_flows.problems(bad))
        self.assertIn("belong to the existing bot: liafi", issues)
        self.assertIn('already used by the flow "MDRT survey"', issues)
        self.assertIn("Choose the step the flow starts with", issues)
        self.assertIn('goes to "missing"', issues)
        self.assertIn("add the message text", issues)


class FlowAdminTests(TestCase):
    def setUp(self):
        from django.test import RequestFactory

        self.factory = RequestFactory()

    def call(self, view, method="get", data=None, **kwargs):
        from django.contrib.messages.storage.fallback import FallbackStorage

        from apps.admin_panel.views import wa_bot_flows

        request = getattr(self.factory, method)("/admin/whatsapp/flows/", data or {})
        request.session = {}
        request._messages = FallbackStorage(request)
        with patch.object(wa_bot_flows, "_get_admin_from_session", return_value=1):
            response = getattr(wa_bot_flows, view)(request, **kwargs)
        return response, [str(m) for m in request._messages]

    def test_build_switch_on_and_guardrails(self):
        response, _ = self.call("flows_list", "post", {"name": "Lead form", "keywords": "Lead, LIAFI"})
        flow = BotFlow.objects.get(name="Lead form")
        self.assertEqual(flow.keywords, "lead, liafi")
        start = flow.steps.get(key="start")
        # LIAFI is the existing bot's word: cannot switch on
        _, notes = self.call("flow_edit", "post", {"action": "toggle"}, flow_id=flow.pk)
        flow.refresh_from_db()
        self.assertFalse(flow.is_active)
        self.assertIn("liafi", notes[0])
        self.call("flow_edit", "post", {"action": "save_flow", "name": "Lead form", "keywords": "lead",
                                        "start_step": "start"}, flow_id=flow.pk)
        self.call("flow_edit", "post", {"action": "add_step", "key": "Ask City", "kind": "question"}, flow_id=flow.pk)
        self.assertTrue(flow.steps.filter(key="ask_city").exists())
        self.call("flow_edit", "post", {"action": "save_step", "step_id": start.pk, "kind": "message",
                                        "text": "Hi!", "opt_label_0": "Share city", "opt_next_0": "ask_city",
                                        "opt_label_1": "Website", "opt_link_1": "https://padosiagent.com"},
                  flow_id=flow.pk)
        city = flow.steps.get(key="ask_city")
        self.call("flow_edit", "post", {"action": "save_step", "step_id": city.pk, "kind": "question",
                                        "text": "Your city?", "save_as": "city", "validation": "text"},
                  flow_id=flow.pk)
        start.refresh_from_db()
        self.assertEqual(start.options, [{"label": "Share city", "next": "ask_city"},
                                         {"label": "Website", "next": "", "link": "https://padosiagent.com"}])
        _, notes = self.call("flow_edit", "post", {"action": "toggle"}, flow_id=flow.pk)
        flow.refresh_from_db()
        self.assertTrue(flow.is_active, notes)
        # Breaking a live flow switches it off
        _, notes = self.call("flow_edit", "post", {"action": "save_step", "step_id": start.pk, "kind": "message",
                                                   "text": "", "opt_label_0": "Share city",
                                                   "opt_next_0": "ask_city"}, flow_id=flow.pk)
        flow.refresh_from_db()
        self.assertFalse(flow.is_active)
        self.assertTrue(any("switched OFF" in n for n in notes))

    def test_copy_delete_and_answers_csv(self):
        flow = make_flow(active=True)
        response, _ = self.call("flow_edit", "post", {"action": "duplicate"}, flow_id=flow.pk)
        copy = BotFlow.objects.get(name="MDRT survey (copy)")
        self.assertEqual((copy.is_active, copy.keywords, copy.steps.count()), (False, "", flow.steps.count()))
        BotFlowResponse.objects.create(flow=flow, phone_number="919800000001", answers={"name": "=HYPERLINK(1)"})
        response, _ = self.call("flow_responses", "get", {"csv": "1"}, flow_id=flow.pk)
        self.assertIn("'=HYPERLINK(1)", response.content.decode("utf-8"))  # no formula in Excel
        self.call("flow_edit", "post", {"action": "delete_flow", "confirm_name": "wrong"}, flow_id=copy.pk)
        self.assertTrue(BotFlow.objects.filter(pk=copy.pk).exists())
        self.call("flow_edit", "post", {"action": "delete_flow", "confirm_name": copy.name}, flow_id=copy.pk)
        self.assertFalse(BotFlow.objects.filter(pk=copy.pk).exists())

    def test_pages_render(self):
        flow = make_flow()
        for view, kwargs in (("flows_list", {}), ("flow_edit", {"flow_id": flow.pk}),
                             ("flow_responses", {"flow_id": flow.pk})):
            response, _ = self.call(view, **kwargs)
            self.assertEqual(response.status_code, 200, view)


class FlowEndTests(TestCase):
    def test_flow_ending_after_a_question_still_answers(self):
        """Found in the simulator: without this the normal bot's welcome replied after the last answer."""
        flow = BotFlow.objects.create(name="Short", keywords="shortflow", is_active=True, start_step="ask")
        BotFlowStep.objects.create(flow=flow, key="ask", kind="question", text="Your name?", save_as="name")
        session = WaBotSession.objects.create(phone_number="919800000124")
        self.assertEqual(process_message(session, "shortflow"), "Your name?")
        session.refresh_from_db()
        self.assertEqual(process_message(session, "Ramesh"), custom_flows.DONE_TEXT)
        self.assertTrue(BotFlowResponse.objects.get(flow=flow).completed)
