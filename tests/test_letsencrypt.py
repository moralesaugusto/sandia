import datetime
import os
import stat
import sys

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from test_dns_routes import (
    dns_settings,  # noqa: F401  (the fixture that turns Unbound on)
)

from sandia import letsencrypt as le
from sandia.dns import certs

NAME = "dns.example.com"


def make_pem(names, days=90):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=abs(days) + 10))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )


FAKE_CERTBOT = """#!{python}
import os, sys
sys.path.insert(0, {tests!r})
args = sys.argv[1:]
open(os.environ["FAKE_CERTBOT_LOG"], "a").write(" ".join(args) + "\\n")
if os.environ.get("FAKE_CERTBOT_FAIL"):
    print("Challenge failed for domain " + args[args.index("-d") + 1] if "-d" in args else "renewal failed")
    sys.exit(1)
if "--dry-run" in args:
    print("The dry run was successful.")
    sys.exit(0)
from test_letsencrypt import make_pem
names = [args[i + 1] for i, a in enumerate(args) if a == "-d"] or os.environ["FAKE_CERTBOT_NAMES"].split(",")
live = os.path.join(args[args.index("--config-dir") + 1], "live", "sandia")
os.makedirs(live, exist_ok=True)
cert, key = make_pem(names)
open(os.path.join(live, "fullchain.pem"), "wb").write(cert)
open(os.path.join(live, "privkey.pem"), "wb").write(key)
print("Congratulations!")
"""


@pytest.fixture(autouse=True)
def _port_80_is_free(monkeypatch):
    monkeypatch.setattr(le, "port_80_free", lambda: True)  # the test user cannot open port 80


@pytest.fixture
def certbot(settings, tmp_path, monkeypatch):
    script = tmp_path / "certbot"
    script.write_text(FAKE_CERTBOT.format(python=sys.executable, tests=os.path.dirname(__file__)))
    script.chmod(0o755)
    log = tmp_path / "certbot.log"
    log.write_text("")
    monkeypatch.setenv("FAKE_CERTBOT_LOG", str(log))
    monkeypatch.setenv("FAKE_CERTBOT_NAMES", NAME)
    settings.certbot_path = str(script)
    settings.enable_https = True
    return log


@pytest.fixture
def unbound(monkeypatch):
    """Unbound's control socket and DoT port answer, unless a test breaks them."""
    state = {"control_error": None, "tls_error": None, "calls": []}

    async def run_control(settings, *args):
        state["calls"].append(args)
        if state["control_error"]:
            raise le.UnboundControlError(state["control_error"])
        return ""

    async def check_tls(settings, host, port, name):
        return state["tls_error"]

    monkeypatch.setattr(le, "run_control", run_control)
    monkeypatch.setattr(le, "check_tls", check_tls)
    return state


FORM = {"names": NAME, "method": "http", "email": "", "use_gui": "on", "use_dns": "on"}


def test_it_is_optional_nothing_happens_until_it_is_set_up(settings):
    assert not le.load(settings).configured
    cert_path, _key_path = le.startup_pair(settings)
    assert cert_path.parent == settings.tls_dir  # the self-signed pair Sandia always used
    assert not le.base_dir(settings).exists() and not le.trusted_dir(settings).exists()


def test_the_page_explains_how_to_install_certbot_when_it_is_missing(admin_client, settings):
    settings.certbot_path = "/nonexistent/certbot"
    page = admin_client.get("/settings").text
    assert "./install.sh --letsencrypt" in page and "Optional." in page
    response = admin_client.post("/settings/certificates/issue", data=FORM)
    assert response.status_code == 303
    assert not le.trusted_dir(settings).exists()  # nothing was changed
    assert "certbot is not installed" in "".join(text for _level, text in le.preflight(settings, le.load(settings)))


def test_only_admins_can_use_the_page(operator_client):
    assert operator_client.get("/settings/certificates").status_code == 403
    assert "Let's Encrypt" not in operator_client.get("/settings").text  # the section is for admins only
    assert operator_client.post("/settings/certificates/issue", data=FORM).status_code == 403
    assert operator_client.post("/settings/certificates/off").status_code == 403


def test_names_and_secrets_are_checked():
    assert le.parse_names("DNS.Example.com, dns.example.com  sandia.example.com", "http") == [NAME, "sandia.example.com"]
    for bad in ("192.168.1.2", "localhost", "-bad.example.com", "a b.c", "x_y.example.com"):
        with pytest.raises(le.LetsEncryptError):
            le.parse_names(bad, "http")
    with pytest.raises(le.LetsEncryptError):
        le.parse_names("*.example.com", "http")
    assert le.parse_names("*.example.com", "cloudflare") == ["*.example.com"]
    assert le.parse_email("") == "" and le.parse_email("a@example.com") == "a@example.com"
    with pytest.raises(le.LetsEncryptError):
        le.parse_email("not an email")


def test_certbot_is_called_with_an_argument_list_and_no_secret(settings):
    settings.acme_server = ""
    config = le.LeConfig(names=[NAME, "x.example.com"], method="cloudflare", email="a@example.com")
    le.save_credentials(settings, "cloudflare", {"cloudflare_token": "T" * 40})
    args = le.request_args(settings, config, dry_run=True)
    assert isinstance(args, list) and args[:2] == ["certbot", "certonly"]
    assert args.count("-d") == 2 and "--dry-run" in args and "--dns-cloudflare" in args
    assert "T" * 40 not in " ".join(args)  # the token is only in its file
    path = le._credentials_path(settings, "cloudflare")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and "T" * 40 in path.read_text()
    assert "--register-unsafely-without-email" in le.request_args(settings, le.LeConfig(names=[NAME]), dry_run=False)
    with pytest.raises(le.LetsEncryptError):
        le.save_credentials(settings, "cloudflare", {"cloudflare_token": "bad token; rm -rf /"})


def test_a_dry_run_changes_nothing(admin_client, settings, certbot):
    response = admin_client.post("/settings/certificates/check", data=FORM)
    assert response.status_code == 303
    assert "--dry-run" in certbot.read_text()
    assert not le.trusted_dir(settings).exists() and le.live_pair(settings) is None
    assert "test passed" in admin_client.get("/settings").text


def test_issuing_installs_the_certificate_for_the_web_interface(admin_client, settings, certbot):
    admin_client.post("/settings/certificates/issue", data={**FORM, "use_dns": ""})
    assert "--dry-run" not in certbot.read_text()
    cert_path, key_path = le.trusted_dir(settings) / "cert.pem", le.trusted_dir(settings) / "key.pem"
    assert certs.read_cert(cert_path).names == [NAME]
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert (le.base_dir(settings) / "verify-gui.json").is_file()  # checked again after the restart
    assert le.startup_pair(settings) == (cert_path, key_path)
    assert le.load(settings).last_ok and not le.load(settings).last_error


def test_a_failed_request_changes_nothing(admin_client, settings, certbot, monkeypatch):
    monkeypatch.setenv("FAKE_CERTBOT_FAIL", "1")
    admin_client.post("/settings/certificates/issue", data=FORM)
    assert not le.trusted_dir(settings).exists()
    config = le.load(settings)
    assert "Challenge failed" in config.last_output and "Nothing was changed" in config.last_error


def test_a_certificate_that_does_not_cover_the_name_is_refused(admin_client, settings, certbot, monkeypatch):
    monkeypatch.setenv("FAKE_CERTBOT_NAMES", "other.example.com")
    admin_client.post("/settings/certificates/issue", data={**FORM, "names": NAME})
    # the fake writes whatever it is told only when no -d is given; here -d wins, so cover the unit directly
    cert, key = make_pem(["other.example.com"])
    with pytest.raises(le.LetsEncryptError, match="does not cover"):
        le.check_pair(cert, key, [NAME])


def test_unusable_pairs_are_refused():
    cert, key = make_pem([NAME])
    _other_cert, other_key = make_pem([NAME])
    with pytest.raises(le.LetsEncryptError, match="does not belong"):
        le.check_pair(cert, other_key, [NAME])
    expired, expired_key = make_pem([NAME], days=-5)
    with pytest.raises(le.LetsEncryptError, match="expired"):
        le.check_pair(expired, expired_key, [NAME])
    with pytest.raises(le.LetsEncryptError, match="cannot be read"):
        le.check_pair(b"junk", key, [NAME])
    assert le.check_pair(cert, key, [NAME]).days_left > 80


def test_the_web_interface_falls_back_if_the_new_pair_cannot_be_loaded(settings):
    first, first_key = make_pem([NAME])
    le.deploy_gui(settings, first, first_key, NAME)
    second, second_key = make_pem([NAME])
    le.deploy_gui(settings, second, second_key, NAME)  # the first becomes the previous one
    (le.trusted_dir(settings) / "key.pem").write_text("corrupt")
    cert_path, _key = le.startup_pair(settings)
    assert cert_path.parent == le.previous_dir(settings)  # the earlier certificate
    assert "could not be loaded" in le.load(settings).last_error
    (le.previous_dir(settings) / "key.pem").write_text("corrupt")
    assert le.startup_pair(settings)[0].parent == settings.tls_dir  # and last the self-signed one


@pytest.mark.asyncio
async def test_a_new_certificate_that_does_not_answer_is_rolled_back(settings, monkeypatch):
    settings.enable_https = True
    first, first_key = make_pem([NAME])
    le.deploy_gui(settings, first, first_key, NAME)
    second, second_key = make_pem([NAME])
    le.deploy_gui(settings, second, second_key, NAME)
    restarts = []
    monkeypatch.setattr(le, "schedule_restart", lambda s: restarts.append(1) or True)
    monkeypatch.setattr(le.asyncio, "sleep", lambda s: _done())

    async def failing(settings, host, port, name):
        return "certificate verify failed"

    monkeypatch.setattr(le, "check_tls", failing)
    await le.verify_gui_after_start(settings)
    assert (le.trusted_dir(settings) / "cert.pem").read_bytes() == first  # back to the earlier one
    assert not (le.base_dir(settings) / "verify-gui.json").exists()  # one try only: no loop
    assert "went back to the previous certificate" in le.load(settings).last_error and restarts

    le.deploy_gui(settings, second, second_key, NAME)

    async def working(settings, host, port, name):
        return None

    monkeypatch.setattr(le, "check_tls", working)
    await le.verify_gui_after_start(settings)
    assert (le.trusted_dir(settings) / "cert.pem").read_bytes() == second
    assert le.load(settings).last_ok and not le.load(settings).last_error


async def _done():
    return None


def test_going_back_restores_the_previous_certificate(admin_client, settings, certbot):
    first, first_key = make_pem([NAME])
    le.deploy_gui(settings, first, first_key, NAME)
    admin_client.post("/settings/certificates/issue", data={**FORM, "use_dns": ""})
    assert (le.trusted_dir(settings) / "cert.pem").read_bytes() != first
    admin_client.post("/settings/certificates/revert")
    assert (le.trusted_dir(settings) / "cert.pem").read_bytes() == first
    admin_client.post("/settings/certificates/revert")  # nothing earlier: the self-signed pair is used
    assert not le.trusted_dir(settings).exists()
    assert le.startup_pair(settings)[0].parent == settings.tls_dir


def test_unbound_gets_the_files_and_a_review_for_its_config(admin_client, dns_settings, certbot, unbound):  # noqa: F811
    response = admin_client.post("/settings/certificates/issue", data={**FORM, "use_gui": ""})
    assert response.headers["location"].startswith("/config/review/")  # the DNS config is changed through Review
    cert_path, key_path = certs.cert_paths(dns_settings)
    assert certs.read_cert(cert_path).names == [NAME] and key_path.is_file()
    assert ("reload_keep_cache",) in unbound["calls"]
    assert "dns-letsencrypt" not in admin_client.get(response.headers["location"]).text  # an ordinary Review page
    assert admin_client.get(response.headers["location"]).status_code == 200


def test_unbound_gets_its_previous_files_back_if_it_does_not_accept_the_new_ones(admin_client, dns_settings, certbot, unbound):  # noqa: F811
    old, old_key = make_pem(["old.example.com"])
    certs.install_uploaded(dns_settings, old, old_key)
    unbound["control_error"] = "control socket refused"  # Unbound does not come back after the reload
    settings = dns_settings
    cert_path, _key = certs.cert_paths(settings)

    admin_client.post("/settings/certificates/issue", data={**FORM, "use_gui": ""})
    assert cert_path.read_bytes() == old  # restored
    assert "previous certificate was restored" in le.load(settings).last_error


@pytest.mark.asyncio
async def test_renewal_only_runs_when_the_certificate_is_close_to_expiring(settings, certbot, monkeypatch):
    from sandia.db import create_db_engine

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = create_db_engine(settings)
    config = le.LeConfig(names=[NAME], use_dns=False)
    le.save(settings, config)
    live = le.base_dir(settings) / "certbot" / "live" / "sandia"
    live.mkdir(parents=True)
    cert, key = make_pem([NAME], days=80)
    (live / "fullchain.pem").write_bytes(cert)
    (live / "privkey.pem").write_bytes(key)
    monkeypatch.setattr(le, "schedule_restart", lambda s: True)
    await le.renew_if_due(settings, engine, lambda s: None)
    assert certbot.read_text() == ""  # 80 days left: not yet

    cert, key = make_pem([NAME], days=10)
    (live / "fullchain.pem").write_bytes(cert)
    (live / "privkey.pem").write_bytes(key)
    monkeypatch.setenv("FAKE_CERTBOT_FAIL", "1")
    await le.renew_if_due(settings, engine, lambda s: None)
    assert certbot.read_text().startswith("renew ") and "--cert-name sandia" in certbot.read_text()
    assert "stays in use" in le.load(settings).last_error and not le.has_trusted(settings)  # nothing replaced

    monkeypatch.delenv("FAKE_CERTBOT_FAIL")
    monkeypatch.setattr(le, "run_certbot", _renew_ok(settings, live))
    await le.renew_if_due(settings, engine, lambda s: None)
    assert le.has_trusted(settings) and not le.load(settings).last_error
    from sqlmodel import Session, select

    from sandia.models import AuditLog

    with Session(engine) as session:
        assert [e.success for e in session.exec(select(AuditLog).where(AuditLog.action == "letsencrypt_renew")).all()] == [False, True]


def _renew_ok(settings, live):
    async def run(settings_, args):
        cert, key = make_pem([NAME], days=89)
        (live / "fullchain.pem").write_bytes(cert)
        (live / "privkey.pem").write_bytes(key)
        return True, "renewed"

    return run


def test_turning_it_off_removes_the_settings_and_secrets(admin_client, settings, certbot):
    admin_client.post("/settings/certificates/issue", data={**FORM, "use_dns": "", "method": "cloudflare", "cloudflare_token": "S" * 40})
    assert le.has_credentials(settings, "cloudflare") or le.load(settings).configured
    admin_client.post("/settings/certificates/off")
    assert not le.base_dir(settings).exists() and not le.trusted_dir(settings).exists()
    assert not le.load(settings).configured


def test_secrets_never_reach_the_page_or_the_audit_log(admin_client, settings, certbot):
    secret = "Z" * 40
    admin_client.post("/settings/certificates/issue", data={**FORM, "use_dns": "", "method": "cloudflare", "cloudflare_token": secret})
    assert secret not in admin_client.get("/settings").text
    assert secret not in admin_client.get("/audit").text
    assert secret not in (le.base_dir(settings) / "config.json").read_text()


def test_certificates_are_a_section_of_the_general_page(admin_client):
    page = admin_client.get("/settings").text
    assert page.index('id="certificates"') < page.index("Default lease time")  # above the DHCP settings
    assert page.index("Default lease time") < page.index('name="authoritative"') < page.index("Save")  # Authoritative is the last field
    assert 'href="/settings/certificates"' not in page  # no menu entry of its own
    moved = admin_client.get("/settings/certificates")
    assert moved.status_code == 303 and moved.headers["location"] == "/settings#certificates"  # old links still work
    assert 'href="/settings#certificates"' in admin_client.get("/search/suggest", params={"q": "encrypt"}).text


def test_the_menu_lists_advanced_certificates_right_after_advanced_options(admin_client):
    import re

    nav = admin_client.get("/").text
    nav = nav[nav.index("<nav") : nav.index("</nav>")]
    group = nav[nav.index(">Advanced Settings<") :]
    group = group[: group.index("</details>")]
    labels = [text.strip() for text in re.findall(r'<a href="/[^"]*"[^>]*>\s*([^<]+?)\s*</a>', group)]
    assert labels.index("Advanced Certificates") == labels.index("Advanced options") + 1
    assert "General" not in labels
