"""Homepage hero tiles show the top nearby agent per segment, ranked like /find-agents."""

from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse


def fake_agent(agent_id, name, nearby=True):
    return SimpleNamespace(
        id=agent_id,
        display_name=name,
        is_nearby=nearby,
        average_rating=4.66,
        review_count=12,
        experience_years=9,
        has_distance=True,
        formatted_distance="1.2 km",
        is_verified_agent=True,
        state_code="gj",
        agent_slug=f"agent-{agent_id}",
        profile=SimpleNamespace(
            profile_photo_path="", profile_photo_url="/static/img/avatar-icon.jpg"
        ),
    )


def ranked(*agents):
    return list(agents), None, None, "rating", False, 1


class HeroTopAgentsTests(TestCase):
    def setUp(self):
        cache.clear()

    def get(self):
        return self.client.get(reverse("home:hero_top_agents"))

    def save_pincode(self):
        session = self.client.session
        session["last_pincode"] = "380007"
        session.save()

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_no_saved_location_returns_nothing_without_ranking(self, ranking):
        self.assertEqual(self.get().json(), {"agents": []})
        ranking.assert_not_called()

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_picks_first_nearby_agent_for_each_tile(self, ranking):
        self.save_pincode()
        seen = []

        def rank(req):
            seen.append(req.GET.get("InsuranceType"))
            n = len(seen)
            return ranked(
                fake_agent(100 + n, "Far Away", nearby=False),
                fake_agent(n, f"Agent {n}"),
            )

        ranking.side_effect = rank
        agents = self.get().json()["agents"]

        self.assertEqual(
            seen,
            ["Health Insurance", "Life Insurance", "Motor Insurance", "SME Insurance"],
        )
        self.assertEqual(
            [(a["index"], a["name"]) for a in agents],
            [(0, "Agent 1"), (1, "Agent 2"), (2, "Agent 3"), (3, "Agent 4")],
        )
        first = agents[0]
        self.assertEqual(first["url"], "/gj/agent-1/")
        self.assertEqual(first["rating"], 4.7)
        self.assertEqual(
            first["photo"], ""
        )  # no uploaded photo: tile keeps its sample photo

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_one_agent_is_never_shown_on_two_tiles(self, ranking):
        """The same top agent ranks first in every segment: each tile falls to the next new agent."""
        self.save_pincode()
        asha, ravi, mina = (
            fake_agent(1, "Asha"),
            fake_agent(2, "Ravi"),
            fake_agent(3, "Mina"),
        )
        ranking.side_effect = [
            ranked(asha, ravi),
            ranked(asha, ravi, mina),
            ranked(asha, ravi, mina),
            ranked(asha, ravi),
        ]
        agents = self.get().json()["agents"]
        # The 4th tile has no new nearby agent left, so it keeps its sample photo.
        self.assertEqual(
            [(a["index"], a["name"]) for a in agents],
            [(0, "Asha"), (1, "Ravi"), (2, "Mina")],
        )

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_segment_without_nearby_agent_or_with_error_is_skipped(self, ranking):
        session = self.client.session
        session["last_lat"], session["last_lng"] = "23.01", "72.56"
        session.save()
        ranking.side_effect = [
            ranked(fake_agent(1, "Far Away", nearby=False)),
            RuntimeError("db down"),
            ranked(fake_agent(2, "Ravi Shah")),
            ranked(),
        ]
        agents = self.get().json()["agents"]
        self.assertEqual([(a["index"], a["name"]) for a in agents], [(2, "Ravi Shah")])
