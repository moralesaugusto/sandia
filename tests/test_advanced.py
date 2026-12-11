import json
import time

from conftest import login, make_client

from sandia import advanced

NEW_SUBNET = {"network": "10.9.0.0", "netmask": "255.255.255.0", "range_start": "10.9.0.10", "range_end": "10.9.0.99", "routers": "10.9.0.1"}
BANNER = 'action="/config/rollback"'


def _apply(client):
    location = client.post("/subnets/new", data=NEW_SUBNET).headers["location"]
    assert client.post(f"{location}/apply").status_code == 303


def _apply_pending(client):
    location = client.post("/subnets/new", data={**NEW_SUBNET, "network": "10.7.0.0", "range_start": "10.7.0.10", "range_end": "10.7.0.20"}).headers["location"]
    client.post(f"{location}/apply")


def _save(client, **changes):
    data = {"rollback_banner": "on", "rollback_minutes": 10, "backups_kept": 0, "dhcp_log_mb": 2, "dns_log_lines": 60_000, "sample_seconds": 60, "page_size": 250, "session_hours": 336}
    data.update(changes)
    data = {k: v for k, v in data.items() if v is not None}
    return client.post("/settings/advanced", data=data)


def test_defaults_match_what_sandia_did_before(settings):
    options = advanced.get(settings)
    assert (options.rollback_banner, options.rollback_seconds, options.backups_kept, options.dhcp_log_bytes) == (True, 600, 0, 2_000_000)
    assert (options.dns_log_lines, options.sample_seconds, options.page_size, options.session_hours) == (60_000, 60, 250, 336)


def test_unknown_or_broken_saved_values_fall_back(settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "advanced.json").write_text(json.dumps({"rollback_minutes": 7, "page_size": 100, "dhcp_log_mb": "x"}))
    options = advanced.get(settings)
    assert options.rollback_minutes == 10 and options.page_size == 100 and options.dhcp_log_mb == 2
    (settings.data_dir / "advanced.json").write_text("not json")
    assert advanced.get(settings).page_size == 250


def test_only_admins_open_the_page(operator_client):
    assert operator_client.get("/settings/advanced").status_code == 403
    assert operator_client.post("/settings/advanced", data={}).status_code == 403


def test_the_page_lists_every_option(admin_client):
    page = admin_client.get("/settings/advanced").text
    for label in ("Offer to roll back after a change", "Backups kept", "DHCP log read per request", "DNS log lines read", "DNS statistics sampling", "Query log rows per page", "Stay signed in for"):
        assert label in page


def test_invalid_choices_are_refused_and_nothing_is_saved(admin_client, settings):
    response = _save(admin_client, rollback_minutes=7)
    assert response.status_code == 303
    assert not (settings.data_dir / "advanced.json").exists()
    assert "Not a valid choice" in admin_client.get("/settings/advanced").text


def test_the_rollback_banner_can_be_turned_off_and_back_on(admin_client, settings):
    _apply(admin_client)
    assert BANNER in admin_client.get("/subnets").text
    _save(admin_client, rollback_banner=None)  # unchecked boxes are not sent
    assert BANNER not in admin_client.get("/subnets").text
    assert next(settings.backup_dir.glob("dhcpd.conf.*"))  # a backup was still taken
    _save(admin_client)
    assert BANNER in admin_client.get("/subnets").text


def test_the_rollback_window_follows_the_option(admin_client, settings):
    _save(admin_client, rollback_minutes=60)
    _apply(admin_client)
    record = json.loads((settings.data_dir / "last-apply.json").read_text())
    assert record["window"] == 3600
    record["applied_at"] = time.time() - 1800  # past the old 10 minutes, inside the hour
    (settings.data_dir / "last-apply.json").write_text(json.dumps(record))
    assert BANNER in admin_client.get("/subnets").text
    record["applied_at"] = time.time() - 3700
    (settings.data_dir / "last-apply.json").write_text(json.dumps(record))
    assert BANNER not in admin_client.get("/subnets").text


def test_old_backups_are_pruned_to_the_chosen_number(admin_client, settings):
    _save(admin_client, backups_kept=10)
    _apply(admin_client)  # creates the backup directory the way Sandia does
    for old in settings.backup_dir.glob("dhcpd.conf.*"):
        old.unlink()
    for n in range(14):
        (settings.backup_dir / f"dhcpd.conf.2020010100000{n:02d}000000").write_text("old")
    other = settings.backup_dir / "unrelated.20200101"
    other.write_text("keep")
    _apply_pending(admin_client)
    kept = sorted(p.name for p in settings.backup_dir.glob("dhcpd.conf.*"))
    assert len(kept) == 10 and kept[-1] > "dhcpd.conf.2021"  # the new backup is among them
    assert other.exists()  # only this service's backups are touched


def test_log_windows_come_from_the_options(settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "advanced.json").write_text(json.dumps({"dhcp_log_mb": 5, "dns_log_lines": 120_000}))
    options = advanced.get(settings)
    assert options.dhcp_log_bytes == 5_000_000 and options.dhcp_journal_lines == 50_000
    assert options.dns_log_lines == 120_000 and options.dns_log_bytes > 15_000_000


def test_a_session_ends_after_the_chosen_time(admin_client, app):
    assert admin_client.get("/subnets").status_code == 200
    _save(admin_client, session_hours=1)
    assert admin_client.get("/subnets").status_code == 200  # signed in a moment ago
    other = make_client(app)
    login(other, "admin", "admin-pass-123")
    import itsdangerous  # noqa: F401  (the cookie is signed; age is checked from the stored login time)

    original = time.time
    try:
        time.time = lambda: original() + 2 * 3600
        assert other.get("/subnets").status_code == 303  # back to the login page
    finally:
        time.time = original
