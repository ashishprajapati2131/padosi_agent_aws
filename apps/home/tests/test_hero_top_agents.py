"""Homepage hero tiles show the top nearby agent per segment, ranked like /find-agents."""

from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse


def fake_agent(name, nearby, slug):
    return SimpleNamespace(
        display_name=name,
        is_nearby=nearby,
        average_rating=4.66,
        review_count=12,
        experience_years=9,
        has_distance=True,
        formatted_distance="1.2 km",
        is_verified_agent=True,
        state_code="gj",
        agent_slug=slug,
        profile=SimpleNamespace(
            profile_photo_path="", profile_photo_url="/static/img/avatar-icon.jpg"
        ),
    )


class HeroTopAgentsTests(TestCase):
    def setUp(self):
        cache.clear()

    def get(self):
        return self.client.get(reverse("home:hero_top_agents"))

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_no_saved_location_returns_nothing_without_ranking(self, ranking):
        res = self.get()
        self.assertEqual(res.json(), {"agents": []})
        ranking.assert_not_called()

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_picks_first_nearby_agent_for_each_tile(self, ranking):
        session = self.client.session
        session["last_pincode"] = "380007"
        session.save()
        seen = []

        def rank(req):
            seen.append(req.GET.get("InsuranceType"))
            return (
                [
                    fake_agent("Far Away", False, "far"),
                    fake_agent("Asha Patel", True, "asha-patel"),
                ],
                None,
                None,
                "rating",
                False,
                1,
            )

        ranking.side_effect = rank
        agents = self.get().json()["agents"]

        self.assertEqual(
            seen,
            ["Health Insurance", "Life Insurance", "Motor Insurance", "SME Insurance"],
        )
        self.assertEqual([a["index"] for a in agents], [0, 1, 2, 3])
        first = agents[0]
        self.assertEqual(first["name"], "Asha Patel")
        self.assertEqual(first["url"], "/gj/asha-patel/")
        self.assertEqual(first["rating"], 4.7)
        self.assertEqual(
            first["photo"], ""
        )  # no uploaded photo: tile keeps its illustration

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_segment_without_nearby_agent_or_with_error_is_skipped(self, ranking):
        session = self.client.session
        session["last_lat"], session["last_lng"] = "23.01", "72.56"
        session.save()
        ranking.side_effect = [
            ([fake_agent("Far Away", False, "far")], None, None, "rating", False, 1),
            RuntimeError("db down"),
            ([fake_agent("Ravi Shah", True, "ravi")], None, None, "rating", False, 1),
            ([], None, None, "rating", False, 1),
        ]
        agents = self.get().json()["agents"]
        self.assertEqual([(a["index"], a["name"]) for a in agents], [(2, "Ravi Shah")])
