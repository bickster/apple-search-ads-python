from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

import pandas as pd
import pytest
from requests.exceptions import Timeout

from apple_search_ads import AppleSearchAdsClient

START = "2026-11-30"
END = "2026-12-06"
METRICS = ["spend", "impressions", "taps", "installs"]


@pytest.fixture
def client():
    return AppleSearchAdsClient(
        client_id="test_client_id",
        team_id="test_team_id",
        key_id="test_key_id",
        private_key_content="test_key",
        org_id="1",
    )


def campaign_row(campaign, app, country, units, date=START):
    metadata = {"id": campaign, "promotedObjectId": app}
    if country is not None:
        metadata["countryOrRegion"] = country
    return {
        "metadata": metadata,
        "granularMetrics": [
            {
                "date": date,
                "localSpend": {"amount": str(Decimal("0.25") * units), "currency": "USD"},
                "impressions": 10 * units,
                "taps": 2 * units,
                "totalInstalls": units,
                "totalNewDownloads": units,
                "totalRedownloads": 0,
                "tapInstalls": units,
                "viewInstalls": 0,
                "tapNewDownloads": units,
                "tapRedownloads": 0,
                "viewNewDownloads": 0,
                "viewRedownloads": 0,
            }
        ],
    }


@patch.object(AppleSearchAdsClient, "_make_request")
def test_campaign_report_group_by_preserves_daily_metrics_and_legacy_columns(request, client):
    rows = [campaign_row(10, 123, "US", 2), campaign_row(10, 123, None, 1)]
    request.return_value = {"result": {"rows": rows}}

    assert client.get_campaign_report_raw(START, END, group_by=["countryOrRegion"]) == rows
    grouped = client.get_campaign_report(START, END, group_by=["countryOrRegion"])
    for call in request.call_args_list:
        assert call.args[0].endswith("/reports/apps/campaigns/query")
        assert call.kwargs["json_data"]["groupBy"] == ["countryOrRegion"]
        assert call.kwargs["json_data"]["timeRange"]["granularity"] == "DAILY"
    assert grouped["country_or_region"].tolist() == ["US", None]
    assert grouped["date"].tolist() == [START, START]

    ungrouped = client.get_campaign_report(START, END)
    assert "groupBy" not in request.call_args.kwargs["json_data"]
    pd.testing.assert_frame_equal(ungrouped, grouped.drop(columns="country_or_region"))


@pytest.mark.parametrize("include_basic", [True, False])
def test_country_spend_reconciles_across_campaigns_and_accounts(client, include_basic):
    client.include_basic = include_basic
    grouped = {
        "1": [
            campaign_row(10, 123, "us", 2),
            campaign_row(10, 123, "GB", 1),
            campaign_row(11, 123, "US", 4),
            campaign_row(12, 456, None, 3, date=END),
            campaign_row(10, 123, "US", 9, date="2026-12-07"),
        ],
        "2": [campaign_row(20, 123, "US", 8), campaign_row(20, 123, None, 5)],
    }
    ungrouped = {
        "1": [
            campaign_row(10, 123, None, 3),
            campaign_row(11, 123, None, 4),
            campaign_row(12, 456, None, 3, date=END),
            campaign_row(10, 123, None, 9, date="2026-12-07"),
        ],
        "2": [campaign_row(20, 123, None, 13)],
    }

    def make_request(url, *, method, json_data, retry_budget):
        if client.org_id == "3":
            raise Timeout("Account unavailable")
        reports = grouped if "groupBy" in json_data else ungrouped
        return {"result": {"rows": reports[client.org_id]}}

    with (
        patch.object(
            client, "_get_acls", return_value=[{"adAccount": {"id": n}} for n in (1, 2, 3)]
        ),
        patch.object(
            client,
            "_get_ad_account",
            side_effect=lambda org: (
                {"productFeatures": [client._BASIC_PRODUCT_FEATURE]} if org == "2" else {}
            ),
        ),
        patch.object(client, "_make_request", side_effect=make_request),
    ):
        by_country = client.get_daily_spend_by_app_and_country(datetime.fromisoformat(START), END)
        by_app = client.get_daily_spend_by_app(START, END)

    assert client.org_id == "1"
    assert list(by_country) == [
        "date",
        "app_id",
        "country_or_region",
        *METRICS,
        "campaigns",
        "cpi",
        "ctr",
        "cvr",
    ]
    expected_keys = [(START, "123", "GB"), (START, "123", "US")]
    if include_basic:
        expected_keys.append((START, "123", None))
    expected_keys.append((END, "456", None))
    assert list(by_country.iloc[:, :3].itertuples(index=False, name=None)) == expected_keys
    us = by_country.loc[by_country["country_or_region"] == "US"].iloc[0]
    assert us["spend"] == Decimal("3.50" if include_basic else "1.50")
    assert isinstance(us["spend"], Decimal)
    assert us["campaigns"] == (3 if include_basic else 2)
    assert (us["cpi"], us["ctr"], us["cvr"]) == (0.25, 20.0, 50.0)
    pd.testing.assert_frame_equal(
        by_country.groupby(["date", "app_id"])[METRICS].sum(),
        by_app.set_index(["date", "app_id"])[METRICS],
    )


@patch.object(AppleSearchAdsClient, "_make_request")
def test_country_spend_single_account_empty_and_legacy_float(request, client):
    client.strict = False
    request.return_value = {"result": {"rows": []}}
    assert client.get_daily_spend_by_app_and_country(START, END, fetch_all_orgs=False).empty

    request.return_value = {"result": {"rows": [campaign_row(10, 123, None, 2)]}}
    row = client.get_daily_spend_by_app_and_country(START, END, fetch_all_orgs=False).iloc[0]
    assert row["country_or_region"] is None
    assert isinstance(row["spend"], float)
    assert row["spend"] == 0.5

    request.side_effect = Timeout("Account unavailable")
    with pytest.raises(Timeout):
        client.get_daily_spend_by_app_and_country(START, END, fetch_all_orgs=False)


@patch.object(AppleSearchAdsClient, "_make_request")
def test_country_spend_keeps_reported_amounts_and_reconciles_signed_differences(request, client):
    ungrouped = [campaign_row(10, 123, None, 3), campaign_row(20, 456, None, 5)]
    grouped = [
        campaign_row(10, 123, "US", 2),
        campaign_row(10, 123, None, 1),
        campaign_row(20, 456, "GB", 5),
    ]
    grouped[0]["granularMetrics"][0]["localSpend"]["amount"] = "0.4998"
    grouped[2]["granularMetrics"][0]["localSpend"]["amount"] = "1.2501"

    def make_request(url, *, method, json_data, retry_budget):
        return {"result": {"rows": grouped if "groupBy" in json_data else ungrouped}}

    request.side_effect = make_request
    by_country = client.get_daily_spend_by_app_and_country(START, END, fetch_all_orgs=False)
    by_app = client.get_daily_spend_by_app(START, END, fetch_all_orgs=False)

    assert by_country["country_or_region"].tolist() == ["US", None, "GB", None]
    assert by_country["spend"].tolist() == [
        Decimal("0.4998"),
        Decimal("0.2502"),
        Decimal("1.2501"),
        Decimal("-0.0001"),
    ]
    assert by_country["campaigns"].tolist() == [1, 1, 1, 0]
    pd.testing.assert_frame_equal(
        by_country.groupby(["date", "app_id"])[METRICS].sum(),
        by_app.set_index(["date", "app_id"])[METRICS],
    )


@patch.object(AppleSearchAdsClient, "_make_request")
def test_grouped_request_failure_keeps_ungrouped_account_totals(request, client):
    def make_request(url, *, method, json_data, retry_budget):
        if "groupBy" in json_data:
            raise Timeout("Country report unavailable")
        return {"result": {"rows": [campaign_row(10, 123, None, 5)]}}

    request.side_effect = make_request
    by_country = client.get_daily_spend_by_app_and_country(START, END, fetch_all_orgs=False)
    by_app = client.get_daily_spend_by_app(START, END, fetch_all_orgs=False)

    assert by_country["country_or_region"].tolist() == [None]
    pd.testing.assert_frame_equal(by_country.drop(columns="country_or_region"), by_app)
