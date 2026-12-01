# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the httprequest-lego-provider charm's config status and actions."""

import pathlib
import sys

import ops
import pytest
import yaml

CHARM_DIR = pathlib.Path(__file__).parents[2]
sys.path.insert(0, str(CHARM_DIR / "lib"))
sys.path.insert(0, str(CHARM_DIR / "src"))

from ops import testing  # noqa: E402

import charm  # noqa: E402

# paas-charm 2.0 (ubuntu@26.04 django-framework extension) metadata.
# ops.testing's built-in django-framework extension still targets paas-charm 1.x
# (container "django-app", peer "secret-storage"), so merge the 2.0 extension
# metadata with charm/charmcraft.yaml explicitly.
_CHARMCRAFT = yaml.safe_load((CHARM_DIR / "charmcraft.yaml").read_text())

_META = {
    "name": _CHARMCRAFT["name"],
    "containers": {"app": {"resource": "app-image"}},
    "peers": {"peers": {"interface": "peers"}},
    "provides": {
        "metrics-endpoint": {"interface": "prometheus_scrape"},
        "grafana-dashboard": {"interface": "grafana_dashboard"},
    },
    "requires": {
        **_CHARMCRAFT.get("requires", {}),
        "logging": {"interface": "loki_push_api"},
        "ingress": {"interface": "ingress", "limit": 1},
    },
    "resources": {"app-image": {"type": "oci-image"}},
}

_CONFIG = {
    "options": {
        **_CHARMCRAFT.get("config", {}).get("options", {}),
        "webserver-keepalive": {"type": "int"},
        "webserver-threads": {"type": "int"},
        "webserver-timeout": {"type": "int"},
        "webserver-workers": {"type": "int"},
        "webserver-worker-class": {"type": "string"},
        "django-debug": {"type": "boolean", "default": False},
        "django-allowed-hosts": {"type": "string"},
        "app-secret-key": {"type": "secret"},
    }
}

_ACTIONS = {
    **{
        name: (
            {**spec, "params": spec["properties"]}
            if "properties" in spec and "params" not in spec
            else spec
        )
        for name, spec in _CHARMCRAFT.get("actions", {}).items()
    },
    "rotate-secret-key": {},
    "create-superuser": {
        "params": {
            "username": {"type": "string"},
            "email": {"type": "string"},
        },
        "required": ["username", "email"],
    },
}


@pytest.fixture(name="ctx")
def ctx_fixture(tmp_path: pathlib.Path) -> testing.Context:
    """Create a Scenario Context with paas-charm 2.0 django-framework metadata."""
    (tmp_path / "charmcraft.yaml").write_text((CHARM_DIR / "charmcraft.yaml").read_text())
    return testing.Context(
        charm.DjangoCharm,
        meta=_META,
        config=_CONFIG,
        actions=_ACTIONS,
        charm_root=tmp_path,
    )


class TestRequiredConfigStatus:
    """Test required git-repo and git-ssh-key config validation during reconcile."""

    def test_missing_git_repo_sets_blocked(self, ctx: testing.Context):
        """When git-repo is not set, unit status should be BlockedStatus."""
        container = testing.Container("app", can_connect=True)
        state = testing.State(
            containers={container},
            config={"git-ssh-key": "some-key"},
            leader=True,
        )
        state_out = ctx.run(ctx.on.config_changed(), state)
        assert isinstance(state_out.unit_status, ops.BlockedStatus)
        assert "git-repo" in state_out.unit_status.message

    def test_missing_git_ssh_key_sets_blocked(self, ctx: testing.Context):
        """When git-ssh-key is not set, unit status should be BlockedStatus."""
        container = testing.Container("app", can_connect=True)
        state = testing.State(
            containers={container},
            config={"git-repo": "git+ssh://user@host/repo"},
            leader=True,
        )
        state_out = ctx.run(ctx.on.config_changed(), state)
        assert isinstance(state_out.unit_status, ops.BlockedStatus)
        assert "git-ssh-key" in state_out.unit_status.message

    def test_both_config_present_no_config_error(self, ctx: testing.Context):
        """When both git-repo and git-ssh-key are set, config validation passes."""
        container = testing.Container(
            "app",
            can_connect=True,
            execs={testing.Exec(["sh"])},
        )
        state = testing.State(
            containers={container},
            config={
                "git-repo": "git+ssh://user@host/repo",
                "git-ssh-key": "some-key",
            },
            leader=True,
        )
        state_out = ctx.run(ctx.on.config_changed(), state)
        assert "git-repo" not in state_out.unit_status.message
        assert "git-ssh-key" not in state_out.unit_status.message


class TestActions:
    """Test the four custom actions.

    The actions need the required git configuration and the postgresql relation
    so that the parent's ``is_ready()`` returns True and ``_gen_environment()``
    succeeds.
    """

    _MANAGE_PY = ["python3", "manage.py"]

    def _action_state(self, ctx, *, execs=frozenset()):
        """Create a State from context with the config and relations required."""
        postgresql = testing.Relation(
            "postgresql",
            remote_app_data={
                "endpoints": "10.0.0.1:5432",
                "username": "testuser",
                "password": "testpass",
            },
        )
        return testing.State.from_context(
            ctx,
            leader=True,
            config={
                "git-repo": "git+ssh://user@host/repo",
                "git-ssh-key": "some-key",
            },
            relations={postgresql},
            containers={
                testing.Container(
                    "app",
                    can_connect=True,
                    execs=execs,
                )
            },
        )

    def test_create_user_runs_management_command(self, ctx: testing.Context):
        """create-user generates a password and runs create_user."""
        state = self._action_state(
            ctx,
            execs={testing.Exec(self._MANAGE_PY, stdout="OK")},
        )

        ctx.run(
            ctx.on.action("create-user", params={"username": "testuser"}),
            state,
        )

        cmd = ctx.exec_history["app"][0].command
        assert cmd[:3] == ["python3", "manage.py", "create_user"]
        assert cmd[3] == "testuser"
        assert len(cmd[4]) > 0  # generated password

    def test_create_user_sets_result(self, ctx: testing.Context):
        """create-user sets results from command output."""
        state = self._action_state(
            ctx,
            execs={
                testing.Exec(
                    self._MANAGE_PY,
                    stdout="User created with password xyz",
                )
            },
        )

        ctx.run(
            ctx.on.action("create-user", params={"username": "testuser"}),
            state,
        )

        assert ctx.action_results == {"result": "User created with password xyz"}

    def test_allow_domains_with_both_params(self, ctx: testing.Context):
        """allow-domains passes domains and subdomains."""
        state = self._action_state(
            ctx,
            execs={testing.Exec(self._MANAGE_PY, stdout="OK")},
        )

        ctx.run(
            ctx.on.action(
                "allow-domains",
                params={
                    "username": "testuser",
                    "domains": "example.com,test.com",
                    "subdomains": "sub.example.com",
                },
            ),
            state,
        )

        cmd = ctx.exec_history["app"][0].command
        assert "allow_domains" in cmd
        assert "--domains" in cmd
        assert "example.com,test.com" in cmd
        assert "--subdomains" in cmd
        assert "sub.example.com" in cmd

    def test_allow_domains_fails_without_domains_or_subdomains(self, ctx: testing.Context):
        """allow-domains fails if neither domains nor subdomains."""
        state = self._action_state(ctx)

        with pytest.raises(testing.ActionFailed) as exc_info:
            ctx.run(
                ctx.on.action("allow-domains", params={"username": "testuser"}),
                state,
            )

        assert "domains" in exc_info.value.message.lower()

    def test_allow_domains_only_domains(self, ctx: testing.Context):
        """allow-domains works with only domains (no subdomains)."""
        state = self._action_state(
            ctx,
            execs={testing.Exec(self._MANAGE_PY, stdout="OK")},
        )

        ctx.run(
            ctx.on.action(
                "allow-domains",
                params={"username": "testuser", "domains": "example.com"},
            ),
            state,
        )

        cmd = ctx.exec_history["app"][0].command
        assert "--domains" in cmd
        assert "--subdomains" not in cmd

    def test_revoke_domains_action(self, ctx: testing.Context):
        """revoke-domains calls revoke_domains management command."""
        state = self._action_state(
            ctx,
            execs={testing.Exec(self._MANAGE_PY, stdout="OK")},
        )

        ctx.run(
            ctx.on.action(
                "revoke-domains",
                params={"username": "testuser", "domains": "example.com"},
            ),
            state,
        )

        cmd = ctx.exec_history["app"][0].command
        assert "revoke_domains" in cmd
        assert "--domains" in cmd

    def test_revoke_domains_fails_without_domains_or_subdomains(self, ctx: testing.Context):
        """revoke-domains fails if neither domains nor subdomains."""
        state = self._action_state(ctx)

        with pytest.raises(testing.ActionFailed):
            ctx.run(
                ctx.on.action("revoke-domains", params={"username": "testuser"}),
                state,
            )

    def test_list_domains_action(self, ctx: testing.Context):
        """list-domains calls list_domains and returns output."""
        state = self._action_state(
            ctx,
            execs={
                testing.Exec(
                    self._MANAGE_PY,
                    stdout="domain1.com\ndomain2.com",
                )
            },
        )

        ctx.run(
            ctx.on.action("list-domains", params={"username": "testuser"}),
            state,
        )

        cmd = ctx.exec_history["app"][0].command
        assert cmd == ["python3", "manage.py", "list_domains", "testuser"]
        assert ctx.action_results == {"result": "domain1.com\ndomain2.com"}

    def test_action_handles_exec_error(self, ctx: testing.Context):
        """Actions handle ExecError and fail with stderr message."""
        state = self._action_state(
            ctx,
            execs={
                testing.Exec(
                    self._MANAGE_PY,
                    return_code=1,
                    stderr="User already exists",
                )
            },
        )

        with pytest.raises(testing.ActionFailed) as exc_info:
            ctx.run(
                ctx.on.action("create-user", params={"username": "testuser"}),
                state,
            )

        assert "User already exists" in exc_info.value.message
