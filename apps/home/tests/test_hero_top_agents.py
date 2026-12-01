"""Homepage hero tiles show the top nearby agent per segment, ranked like /find-agents."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

ALL_SEGMENTS = ("health", "life", "motor", "sme")


def fake_agent(agent_id, name, nearby=True, segments=ALL_SEGMENTS):
    segs = [SimpleNamespace(segment_type=s) for s in segments]
    return SimpleNamespace(
        id=agent_id,
        display_name=name,
        is_nearby=nearby,
        insuranceSegments=SimpleNamespace(all=lambda: segs),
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
    def test_one_ranking_serves_all_tiles_by_segment(self, ranking):
        self.save_pincode()
        ranking.return_value = ranked(
            fake_agent(9, "Far Away", nearby=False),
            fake_agent(1, "Life Only", segments=("life",)),
            fake_agent(2, "Health Pro", segments=("health",)),
            fake_agent(3, "Motor Pro", segments=("motor",)),
            fake_agent(4, "SME Pro", segments=("sme",)),
        )
        agents = self.get().json()["agents"]

        ranking.assert_called_once()
        self.assertEqual(
            ranking.call_args[0][0].GET.dict(), {}
        )  # unfiltered: one ranking for all tiles
        self.assertEqual(
            [(a["index"], a["name"]) for a in agents],
            [(0, "Health Pro"), (1, "Life Only"), (2, "Motor Pro"), (3, "SME Pro")],
        )
        self.assertEqual(agents[0]["url"], "/gj/agent-2/")
        self.assertEqual(agents[0]["rating"], 4.7)
        self.assertEqual(
            agents[0]["photo"], ""
        )  # no uploaded photo: tile keeps its sample photo

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_one_agent_is_never_shown_on_two_tiles(self, ranking):
        """The top agent covers every segment: later tiles fall to the next new agent."""
        self.save_pincode()
        ranking.return_value = ranked(
            fake_agent(1, "Asha"), fake_agent(2, "Ravi"), fake_agent(3, "Mina")
        )
        agents = self.get().json()["agents"]
        # The 4th tile has no new nearby agent left, so it keeps its sample photo.
        self.assertEqual(
            [(a["index"], a["name"]) for a in agents],
            [(0, "Asha"), (1, "Ravi"), (2, "Mina")],
        )

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_cache_hit_skips_ranking(self, ranking):
        self.save_pincode()
        ranking.return_value = ranked(fake_agent(1, "Asha"))
        first = self.get().json()
        second = self.get().json()
        self.assertEqual(first, second)
        ranking.assert_called_once()

    @patch("apps.home.views.pages.fetch_filtered_agents_list")
    def test_cache_misses_are_rate_limited_per_ip(self, ranking):
        ranking.return_value = ranked(fake_agent(1, "Asha"))
        self.save_pincode()
        self.get()
        session = self.client.session
        session["last_pincode"] = (
            "380009"  # new location -> another cache miss right away
        )
        session.save()
        self.assertEqual(self.get().json(), {"agents": []})
        ranking.assert_called_once()

    @patch(
        "apps.home.views.pages.fetch_filtered_agents_list",
        side_effect=RuntimeError("db down"),
    )
    def test_ranking_error_returns_nothing_and_is_not_cached(self, ranking):
        self.save_pincode()
        self.assertEqual(self.get().json(), {"agents": []})
        self.assertFalse(
            [k for k in getattr(cache, "_cache", {}) if "hero_top_agents_v3" in str(k)]
        )


class SaveLocationIndiaOnlyTests(TestCase):
    def setUp(self):
        cache.clear()

    def post(self, lat, lng):
        return self.client.post(
            reverse("home:save_user_location"),
            data=json.dumps({"lat": lat, "lng": lng}),
            content_type="application/json",
        )

    @patch("apps.home.views.pages.GeocodingService")
    def test_coordinates_outside_india_are_refused_and_not_stored(self, geo):
        for lat, lng in [("40.7", "-74.0"), ("nan", "nan"), ("abc", "72.5")]:
            self.assertEqual(self.post(lat, lng).status_code, 400)
        self.assertNotIn("last_lat", self.client.session)

    @patch("apps.home.views.pages.GeocodingService")
    def test_indian_coordinates_are_stored(self, geo):
        geo.return_value.reverse_geocode.return_value = "Paldi"
        self.assertEqual(self.post("23.01", "72.56").status_code, 200)
        self.assertEqual(self.client.session["last_lat"], "23.01")
