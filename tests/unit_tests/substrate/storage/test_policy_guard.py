# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for three-tier ScopeGuard protection and PolicyGuard enforcement."""

import warnings

import pytest

from corsi.contracts.models import FileAccess, FileChange, ScopeSpec
from corsi.substrate.storage.policy_guard import (
    ISOLATION_RANK,
    ExecEnvPolicy,
    HookResult,
    PolicyDecision,
    PolicyDegradationError,
    PolicyGuard,
    PolicySpec,
    ToolInvocation,
    inspect_command,
    preserves_managed_requirements,
)
from corsi.substrate.storage.scope_guard import (
    TIER1_LOCKED_GLOBS,
    ScopeConfigurationError,
    ScopeGuard,
    ScopeWarning,
    narrow_scope_spec,
    validate_subscope_containment,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# ScopeSpec & Three-Tier Workspace Protection
# ---------------------------------------------------------------------------


def test_scope_spec_allow_executable_agent_config_coercion():
    spec = ScopeSpec(
        ["src/**"],
        readonly_globs=["docs/**"],
        no_access_globs=["secrets/**"],
        allow_executable_agent_config=[".claude/settings.json"],
    )
    assert spec.editable_globs == ("src/**",)
    assert spec.readonly_globs == ("docs/**",)
    assert spec.no_access_globs == ("secrets/**",)
    assert spec.allow_executable_agent_config == (".claude/settings.json",)

    with pytest.raises(TypeError, match="allow_executable_agent_config"):
        ScopeSpec(("src/**",), allow_executable_agent_config=".claude/settings.json")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "tier1_path",
    [
        ".git",
        "sub/.git/hooks/post-checkout",
        ".bashrc",
        "home/.profile",
    ],
)
def test_tier1_locked_paths_always_resolve_no_access_even_with_star_star(tier1_path):
    guard = ScopeGuard(ScopeSpec(("**",), ("**",)))
    assert guard.tier_of(tier1_path) == 1
    assert guard.resolve(tier1_path) == FileAccess.NO_ACCESS
    violations = guard.violations((FileChange(tier1_path, "modified"),))
    assert len(violations) == 1
    assert violations[0].access == FileAccess.NO_ACCESS


def test_custom_guardrail_globs_are_permanently_tier1_no_access():
    guard = ScopeGuard(ScopeSpec(("**",)), guardrail_globs=("infra/keys/**", "deploy.sh"))
    assert guard.tier_of("infra/keys/prod.pem") == 1
    assert guard.tier_of("deploy.sh") == 1
    assert guard.resolve("infra/keys/prod.pem") == FileAccess.NO_ACCESS
    assert guard.resolve("deploy.sh") == FileAccess.NO_ACCESS
    assert guard.tier_of("src/app.py") == 2
    assert guard.resolve("src/app.py") == FileAccess.EDITABLE


@pytest.mark.parametrize("bad_opt_in", ["*", "**", ".*", ".git/hooks/**", ".bashrc"])
def test_tier1_or_broad_wildcard_in_allow_executable_agent_config_raises(bad_opt_in):
    with pytest.raises(ScopeConfigurationError):
        ScopeGuard(ScopeSpec(("**",), allow_executable_agent_config=(bad_opt_in,)))


def test_guardrail_overlap_in_allow_executable_agent_config_raises():
    with pytest.raises(ScopeConfigurationError):
        ScopeGuard(
            ScopeSpec(("**",), allow_executable_agent_config=("custom/**",)),
            guardrail_globs=("custom/secret/**",),
        )


@pytest.mark.parametrize(
    "config_path",
    [
        ".claude/hooks/pre_tool.sh",
        ".claude/settings.json",
        ".codex/config.toml",
        "packages/app/.mcp.json",
    ],
)
def test_d5_vendor_blacklist_removed_unified_scope_enforces_editable(config_path):
    # D5: vendor-specific Tier 3 globs are removed; access follows unified Scope rules.
    broad_guard = ScopeGuard(ScopeSpec(("**",)))
    assert broad_guard.tier_of(config_path) == 2
    assert broad_guard.resolve(config_path) == FileAccess.EDITABLE

    narrow_guard = ScopeGuard(ScopeSpec(("src/**",)))
    assert narrow_guard.resolve(config_path) == FileAccess.HIDDEN
    violations = narrow_guard.violations((FileChange(config_path, "modified"),))
    assert len(violations) == 1
    assert violations[0].access == FileAccess.HIDDEN


def test_d5_advisory_flags_high_risk_and_broad_editable_patterns():
    from corsi.substrate.storage.scope_guard import advisory_high_risk_editable_patterns

    flagged = advisory_high_risk_editable_patterns(
        ("src/**", "**", "Makefile", ".claude/settings.json", "conftest.py")
    )
    assert flagged == ("**", "Makefile", ".claude/settings.json", "conftest.py")


def test_d3_enforce_host_harness_trust_tiers():
    from corsi.substrate.storage.policy_guard import enforce_host_harness_trust

    assert enforce_host_harness_trust(external_host_auth=False, isolation_level="os_light")["allowed"] is True
    assert enforce_host_harness_trust(external_host_auth=True, isolation_level="runc")["auth_trust_tag"] is None

    with pytest.raises(PolicyDegradationError, match="--trust-host-harness"):
        enforce_host_harness_trust(external_host_auth=True, isolation_level="os_light", trust_host_harness=False)

    trusted = enforce_host_harness_trust(external_host_auth=True, isolation_level="os_light", trust_host_harness=True)
    assert trusted["auth_trust_tag"] == "unverified-host-auth"


@pytest.mark.parametrize("flag", ["is_research_benchmark", "has_source_build", "has_high_risk_editable"])
def test_d3_enforce_host_harness_trust_tiers_rejects_high_risk_flags(flag):
    from corsi.substrate.storage.policy_guard import enforce_host_harness_trust

    with pytest.raises(PolicyDegradationError, match="container isolation"):
        enforce_host_harness_trust(
            external_host_auth=True,
            isolation_level="os_light",
            trust_host_harness=True,
            **{flag: True},
        )


def test_tier3_requires_both_editable_and_opt_in_and_respects_no_access_and_readonly():
    opted_in = ScopeGuard(
        ScopeSpec(
            ("src/**", ".claude/settings.json"),
            readonly_globs=(".codex/config.toml",),
            no_access_globs=(".claude/hooks/**",),
            allow_executable_agent_config=(".claude/settings.json", ".codex/config.toml", ".claude/hooks/**"),
        )
    )
    assert opted_in.resolve(".claude/settings.json") == FileAccess.EDITABLE
    assert opted_in.resolve(".codex/config.toml") == FileAccess.READONLY
    assert opted_in.resolve(".claude/hooks/run.sh") == FileAccess.NO_ACCESS

    opt_in_without_editable = ScopeGuard(
        ScopeSpec(("src/**",), allow_executable_agent_config=(".claude/settings.json",))
    )
    assert opt_in_without_editable.resolve(".claude/settings.json") == FileAccess.HIDDEN


def test_empty_scope_still_emits_scope_warning_and_protects_tier1():
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always", ScopeWarning)
        guard = ScopeGuard(ScopeSpec((), (), ()))
    assert len(captured) == 1
    assert "All Scope rules are empty" in str(captured[0].message)
    assert guard.resolve(".git/config") == FileAccess.NO_ACCESS
    assert guard.resolve(".claude/settings.json") == FileAccess.HIDDEN
    assert TIER1_LOCKED_GLOBS


def test_subscope_containment_and_narrow_preserve_allow_executable_conservatively():
    root = {
        "editable": ["**"],
        "readonly": [],
        "no_access": [],
        "allow_executable_agent_config": [".claude/settings.json"],
    }
    # Valid child opt-in subset
    validate_subscope_containment(
        {"editable": [".claude/settings.json"], "allow_executable_agent_config": [".claude/settings.json"]},
        root,
        stage_id="opt",
    )
    # Under D5, child follows parent's unified Scope rules; child still cannot invent opt-ins absent from root.
    validate_subscope_containment({"editable": [".codex/config.toml"]}, root, stage_id="editable_under_root")
    with pytest.raises(ScopeConfigurationError):
        validate_subscope_containment(
            {"editable": ["src/**"], "allow_executable_agent_config": [".codex/config.toml"]},
            root,
            stage_id="bad_opt_in",
        )

    root_spec = ScopeSpec(("**",), allow_executable_agent_config=(".claude/settings.json",))
    narrowed_src = narrow_scope_spec(
        root_spec,
        {"editable": ["src/**"]},
        snapshot_paths=("src/a.py", ".claude/settings.json"),
    )
    assert narrowed_src.allow_executable_agent_config == ()
    assert ".claude/settings.json" in narrowed_src.readonly_globs

    narrowed_cfg = narrow_scope_spec(root_spec, {"editable": [".claude/settings.json"]})
    assert narrowed_cfg.allow_executable_agent_config == (".claude/settings.json",)

    narrowed_explicit_empty = narrow_scope_spec(
        root_spec,
        {"editable": [".claude/settings.json"], "allow_executable_agent_config": []},
    )
    assert narrowed_explicit_empty.allow_executable_agent_config == ()


# ---------------------------------------------------------------------------
# inspect_command
# ---------------------------------------------------------------------------


def test_inspect_command_allows_safe_readonly_and_editable_commands():
    guard = ScopeGuard(ScopeSpec(("src/**",)))
    res = inspect_command("cat src/main.py", scope_guard=guard)
    assert res.allowed is True
    assert res.high_risk is False
    assert res.depth == 0
    assert res.detected_paths == ()

    res_write = inspect_command("cp src/a.py src/b.py", scope_guard=guard)
    assert res_write.allowed is True
    assert res_write.detected_paths == ("src/b.py",)


@pytest.mark.parametrize(
    "cmd",
    [
        "sh -c 'echo evil >> .bashrc'",
        "env FOO=1 bash -c 'chmod +x .git/hooks/pre-commit'",
        "sudo -u root sh -c 'ln -s /tmp/x .bashrc'",
        "xargs -n 1 rm -rf .git/config",
        "timeout 5 bash -c 'git config core.sshCommand evil'",
        "nohup command exec sh -c 'echo x > .zshrc'",
        "trap 'echo x > .bash_profile' EXIT",
    ],
)
def test_inspect_command_unwraps_wrappers_and_blocks_tier1_writes(cmd):
    guard = ScopeGuard(ScopeSpec(("**",)))
    res = inspect_command(cmd, scope_guard=guard)
    assert res.allowed is False
    assert res.high_risk is True
    assert res.depth >= 1
    assert res.detected_paths


def test_inspect_command_enforces_unified_scope_without_vendor_blacklist():
    narrow_guard = ScopeGuard(ScopeSpec(("src/**",)))
    blocked = inspect_command("bash -c 'cp x.json .claude/settings.json'", scope_guard=narrow_guard)
    assert blocked.allowed is False
    assert blocked.detected_paths == (".claude/settings.json",)

    broad_guard = ScopeGuard(ScopeSpec(("**",)))
    allowed = inspect_command("bash -c 'cp x.json .claude/settings.json'", scope_guard=broad_guard)
    assert allowed.allowed is True


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "eval 'rm -rf src'",
        "bash -c 'eval echo hi'",
        "bash -c 'unclosed quote",
        "echo $(whoami)",
        "bash -c 'echo $(id)'",
        "echo `id`",
    ],
)
def test_inspect_command_flags_eval_unparseable_dynamic_subst_and_excess_depth(bad_cmd):
    res = inspect_command(bad_cmd)
    assert res.allowed is False
    assert res.high_risk is True


def test_inspect_command_allows_single_quoted_literal_and_flags_excess_depth():
    # Single-quoted literal at top-level is not executed by shell
    literal = inspect_command("echo '$(not_executed)'")
    assert literal.allowed is True

    deep_cmd = "env sudo nohup command exec bash -c 'echo ok'"
    too_deep = inspect_command(deep_cmd, max_depth=3)
    assert too_deep.allowed is False
    assert too_deep.high_risk is True
    assert too_deep.depth > 3


def test_inspect_command_blocks_path_traversal_and_allows_dev_null():
    guard = ScopeGuard(ScopeSpec(("src/**",)))
    assert inspect_command("echo ok > /dev/null", scope_guard=guard).allowed is True
    traversal = inspect_command("sh -c 'echo x > src/../../.git/config'", scope_guard=guard)
    assert traversal.allowed is False
    assert traversal.high_risk is True

    seq_res = inspect_command(["bash", "-c", "rm -f .bashrc"], scope_guard=guard)
    assert seq_res.allowed is False
    assert seq_res.high_risk is True


# ---------------------------------------------------------------------------
# PolicyGuard
# ---------------------------------------------------------------------------


def test_policy_guard_fixed_chain_hard_hooks_and_anti_openhands_4157():
    scope = ScopeGuard(ScopeSpec(("src/**",), readonly_globs=("docs/**",)))
    policy = PolicySpec(
        writable_globs=("src/**",),
        denied_globs=("src/secrets/**",),
        ask_tools=("bash",),
        deny_tools=("dangerous_tool",),
        allowed_domains=("api.openai.com",),
    )
    guard = PolicyGuard(policy, scope_guard=scope)

    # Hard hook DENY / exit_code=2 cannot be bypassed by auto_approve=True
    assert (
        guard.evaluate(
            ToolInvocation("write_file", target_paths=("src/app.py",)),
            hooks=(HookResult(decision=PolicyDecision.DENY, reason="blocked"),),
            auto_approve=True,
        )
        == PolicyDecision.DENY
    )
    assert (
        guard.evaluate(
            ToolInvocation("write_file", target_paths=("src/app.py",)),
            hooks=(lambda _inv: HookResult(exit_code=2, reason="hard exit"),),
            auto_approve=True,
        )
        == PolicyDecision.DENY
    )

    # Hook ALLOW cannot bypass policy Deny or Ask
    assert (
        guard.evaluate(
            ToolInvocation("dangerous_tool"),
            hooks=(HookResult(decision=PolicyDecision.ALLOW),),
        )
        == PolicyDecision.DENY
    )
    assert (
        guard.evaluate(
            ToolInvocation("bash", command="ls src"),
            hooks=(HookResult(decision=PolicyDecision.ALLOW),),
            auto_approve=False,
        )
        == PolicyDecision.ASK
    )
    assert (
        guard.evaluate(
            ToolInvocation("bash", command="ls src"),
            auto_approve=True,
        )
        == PolicyDecision.ALLOW
    )

    # Anti-OpenHands #4157: security_risk="LOW" NEVER weakens Deny or Ask
    assert (
        guard.evaluate(
            ToolInvocation("write_file", target_paths=("src/secrets/key.txt",), security_risk="LOW"),
            auto_approve=True,
        )
        == PolicyDecision.DENY
    )
    assert (
        guard.evaluate(
            ToolInvocation("bash", command="echo ok", security_risk="LOW"),
            auto_approve=False,
        )
        == PolicyDecision.ASK
    )
    assert (
        guard.evaluate(
            ToolInvocation("write_file", target_paths=(".git/config",), security_risk="LOW"),
            auto_approve=True,
        )
        == PolicyDecision.DENY
    )

    # Read vs write on READONLY, NO_ACCESS, EDITABLE
    assert guard.evaluate(ToolInvocation("read_file", target_paths=("docs/guide.md",))) == PolicyDecision.ALLOW
    assert guard.evaluate(ToolInvocation("write_file", target_paths=("docs/guide.md",))) == PolicyDecision.DENY
    assert guard.evaluate(ToolInvocation("read_file", target_paths=(".git/config",))) == PolicyDecision.DENY
    assert guard.evaluate(ToolInvocation("write_file", target_paths=("src/new.py",))) == PolicyDecision.ALLOW

    # Domain enforcement
    assert guard.evaluate(ToolInvocation("fetch", domains=("api.openai.com",))) == PolicyDecision.ALLOW
    assert guard.evaluate(ToolInvocation("fetch", domains=("evil.example.com",))) == PolicyDecision.DENY


# ---------------------------------------------------------------------------
# preserves_managed_requirements
# ---------------------------------------------------------------------------


def test_preserves_managed_requirements_accepts_narrower_and_rejects_degradation():
    assert list(ISOLATION_RANK) == ["os_light", "runc", "runsc", "microvm"]
    assert PolicySpec().isolation_level == "runc"
    parent = PolicySpec(
        writable_globs=("src/**",),
        denied_globs=(".env", "secrets/**"),
        isolation_level="runc",
        allow_executable_agent_config=(".claude/settings.json",),
        allowed_domains=("*.openai.com",),
    )

    narrower = PolicySpec(
        writable_globs=("src/core/**",),
        denied_globs=(".env", "secrets/**", "*.pem"),
        isolation_level="runsc",
        allow_executable_agent_config=(".claude/settings.json",),
        allowed_domains=("api.openai.com",),
    )
    preserves_managed_requirements(parent, narrower)

    # Widens writable_globs
    with pytest.raises(PolicyDegradationError, match="writable"):
        preserves_managed_requirements(
            parent,
            PolicySpec(
                writable_globs=("**",),
                denied_globs=parent.denied_globs,
                isolation_level="runc",
            ),
        )

    # Drops denied_globs
    with pytest.raises(PolicyDegradationError, match="denied"):
        preserves_managed_requirements(
            parent,
            PolicySpec(
                writable_globs=("src/**",),
                denied_globs=(".env",),
                isolation_level="runc",
            ),
        )

    # Lowers isolation_level
    with pytest.raises(PolicyDegradationError, match="isolation_level"):
        preserves_managed_requirements(
            parent,
            PolicySpec(
                writable_globs=("src/**",),
                denied_globs=parent.denied_globs,
                isolation_level="os_light",
            ),
        )

    # Adds unapproved allow_executable_agent_config
    with pytest.raises(PolicyDegradationError, match="allow_executable_agent_config"):
        preserves_managed_requirements(
            parent,
            PolicySpec(
                writable_globs=("src/**",),
                denied_globs=parent.denied_globs,
                isolation_level="runc",
                allow_executable_agent_config=(".codex/config.toml",),
            ),
        )

    # Adds disallowed domain
    with pytest.raises(PolicyDegradationError, match="allowed_domain"):
        preserves_managed_requirements(
            parent,
            PolicySpec(
                writable_globs=("src/**",),
                denied_globs=parent.denied_globs,
                isolation_level="runc",
                allowed_domains=("evil.com",),
            ),
        )


# ---------------------------------------------------------------------------
# ExecEnvPolicy.sanitize_env
# ---------------------------------------------------------------------------


def test_exec_env_policy_sanitizes_secrets_and_injection_vars():
    host_env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "xterm-256color",
        "HOME": "/home/worker",
        "TMPDIR": "/tmp",
        "USER": "worker",
        "LOGNAME": "worker",
        "CUSTOM_SAFE": "yes",
        "RANDOM_VAR": "drop_me",
        "OPENAI_API_KEY": "sk-secret",
        "ANTHROPIC_AUTH_TOKEN": "tok-secret",
        "AWS_ACCESS_KEY_ID": "AKIA...",
        "AZURE_CLIENT_SECRET": "az-sec",
        "GCP_PROJECT": "gcp-1",
        "GITHUB_TOKEN": "ghp_123",
        "GITCODE_TOKEN": "gc_123",
        "HF_TOKEN": "hf_123",
        "CORSI_RUNNER_SECRET_KEY": "corsi-sec",
        "DB_PASSWORD": "pw",
        "SERVICE_CREDENTIALS": "cred",
        "LD_PRELOAD": "/tmp/evil.so",
        "LD_LIBRARY_PATH": "/tmp/lib",
        "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        "DYLD_LIBRARY_PATH": "/tmp/lib",
        "BASH_ENV": "/tmp/evil.sh",
        "ENV": "/tmp/evil.sh",
        "ZDOTDIR": "/tmp/zdot",
        "PYTHONSTARTUP": "/tmp/startup.py",
    }

    clean = ExecEnvPolicy.sanitize_env(
        host_env,
        extra_allowlist=("CUSTOM_SAFE", "OPENAI_API_KEY", "LD_PRELOAD"),
        cpu_quota_cores=2,
        disable_local_hooks=True,
    )

    for kept in ("PATH", "LANG", "LC_ALL", "TERM", "HOME", "TMPDIR", "USER", "LOGNAME", "CUSTOM_SAFE"):
        assert clean[kept] == host_env[kept]

    for stripped in (
        "RANDOM_VAR",
        "OPENAI_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AZURE_CLIENT_SECRET",
        "GCP_PROJECT",
        "GITHUB_TOKEN",
        "GITCODE_TOKEN",
        "HF_TOKEN",
        "CORSI_RUNNER_SECRET_KEY",
        "DB_PASSWORD",
        "SERVICE_CREDENTIALS",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "PYTHONSTARTUP",
    ):
        assert stripped not in clean

    assert clean["OMP_NUM_THREADS"] == "2"
    assert clean["GOMAXPROCS"] == "2"
    assert clean["CORSI_DISABLE_LOCAL_HOOKS"] == "1"
    assert "CLAUDE_DISABLE_PROJECT_HOOKS" not in clean
    assert "CODEX_DISABLE_PROJECT_CONFIG" not in clean
