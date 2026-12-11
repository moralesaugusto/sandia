import os

import pytest

from sandia import main


def test_permission_error_message_is_actionable():
    exc = PermissionError(13, "Permission denied")
    exc.filename = "/var/lib/sandia"

    message = main._explain_permission_error(exc)

    assert "/var/lib/sandia" in message
    assert "sandia --dummy" in message
    assert "SANDIA_DATA_DIR" in message
    assert "sudo" in message


def test_run_exits_cleanly_instead_of_raising_traceback(monkeypatch, capsys):
    def fake_create_app(settings):
        exc = PermissionError(13, "Permission denied")
        exc.filename = "/var/lib/sandia"
        raise exc

    monkeypatch.setattr(main, "create_app", fake_create_app)

    with pytest.raises(SystemExit) as exc_info:
        main.run(argv=[])

    assert exc_info.value.code == 1
    assert "Permission denied" in capsys.readouterr().err


def test_dummy_cli_flag_sets_env_var(monkeypatch):
    monkeypatch.delenv("SANDIA_DUMMY_DATA", raising=False)

    def fake_create_app(settings):
        raise SystemExit(0)  # stop before actually starting a server

    monkeypatch.setattr(main, "create_app", fake_create_app)

    with pytest.raises(SystemExit):
        main.run(argv=["--dummy"])

    # main.run() sets this via raw os.environ (so it's visible to the rest
    # of the process, e.g. Settings() constructed later) rather than through
    # monkeypatch, so it isn't auto-reverted at teardown - clean it up
    # explicitly or it leaks into every test that runs after this one.
    try:
        assert os.environ["SANDIA_DUMMY_DATA"] == "1"
    finally:
        del os.environ["SANDIA_DUMMY_DATA"]


def test_version_flag_prints_version_and_exits(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main.run(argv=["--version"])

    assert exc_info.value.code == 0
    assert "sandia" in capsys.readouterr().out


def test_set_password_cli_updates_existing_user(tmp_path, monkeypatch):
    from sqlmodel import Session, select

    from sandia.config import Settings
    from sandia.db import create_db_engine
    from sandia.models import User
    from sandia.security import hash_password, verify_password

    monkeypatch.setenv("SANDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("SANDIA_DUMMY_DATA", raising=False)

    settings = Settings()
    engine = create_db_engine(settings)
    with Session(engine) as session:
        session.add(User(username="admin", password_hash=hash_password("old-password"), role="admin"))
        session.commit()

    passwords = iter(["new-secret-password", "new-secret-password"])
    monkeypatch.setattr("getpass.getpass", lambda *args, **kwargs: next(passwords))

    main.run(argv=["--set-password", "admin"])

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "admin")).first()
        assert verify_password("new-secret-password", user.password_hash)
        assert not verify_password("old-password", user.password_hash)


def test_set_password_cli_rejects_mismatched_confirmation(tmp_path, monkeypatch, capsys):
    from sqlmodel import Session

    from sandia.config import Settings
    from sandia.db import create_db_engine
    from sandia.models import User
    from sandia.security import hash_password

    monkeypatch.setenv("SANDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("SANDIA_DUMMY_DATA", raising=False)

    settings = Settings()
    engine = create_db_engine(settings)
    with Session(engine) as session:
        session.add(User(username="admin", password_hash=hash_password("old-password"), role="admin"))
        session.commit()

    passwords = iter(["one-password", "a-different-password"])
    monkeypatch.setattr("getpass.getpass", lambda *args, **kwargs: next(passwords))

    with pytest.raises(SystemExit) as exc_info:
        main.run(argv=["--set-password", "admin"])

    assert exc_info.value.code == 1
    assert "did not match" in capsys.readouterr().err


def test_set_password_cli_unknown_user(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SANDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("SANDIA_DUMMY_DATA", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        main.run(argv=["--set-password", "nobody"])

    assert exc_info.value.code == 1
    assert "No such user" in capsys.readouterr().err


def test_install_service_writes_unit_and_enables_it(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("subprocess.run", lambda cmd, check: calls.append(cmd))
    unit = tmp_path / "sandia.service"

    main._install_service(tmp_path / "bin" / "sandia", unit)

    assert f"ExecStart={tmp_path}/bin/sandia\n" in unit.read_text()
    assert "WantedBy=multi-user.target" in unit.read_text()
    assert calls == [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "sandia.service"]]


def test_install_service_requires_root(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    with pytest.raises(SystemExit) as exc_info:
        main._install_service(tmp_path / "sandia", tmp_path / "sandia.service")

    assert exc_info.value.code == 1
    assert "root" in capsys.readouterr().err
    assert not (tmp_path / "sandia.service").exists()


def test_post_quantum_check_follows_openssl_version(monkeypatch):
    monkeypatch.setattr(main.ssl, "OPENSSL_VERSION_INFO", (3, 4, 0, 0, 0))
    assert not main.post_quantum_tls_available()
    monkeypatch.setattr(main.ssl, "OPENSSL_VERSION_INFO", (3, 5, 1, 0, 0))
    assert main.post_quantum_tls_available()


def test_install_service_keeps_a_different_existing_unit(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("subprocess.run", lambda cmd, check: None)
    unit = tmp_path / "sandia.service"
    unit.write_text("[Service]\nEnvironment=SANDIA_PORT=8443\n")

    main._install_service(tmp_path / "sandia", unit)

    assert "SANDIA_PORT=8443" in (tmp_path / "sandia.service.bak").read_text()
    assert "ExecStart=" in unit.read_text()
    assert "kept the old one" in capsys.readouterr().out

    main._install_service(tmp_path / "sandia", unit)  # identical now: no new backup message
    assert "kept the old one" not in capsys.readouterr().out
