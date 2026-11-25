"""What `nymeria init` writes into the bootstrap admin's default tool set.

TUI-free single source of truth shared by the core-tools screen (what it
offers), the review screen (what it summarizes), and finalize (what it writes
to ``data/users/default/profile.json``). The core seed is the backend's own
``tools.core_seed_tool_names`` (shared with its profile seeding): all of
``SEED_TOOLS`` minus the capability-expansion tools; the core-tools screen lets
the operator untick any of them (``kept_core_tool_names``, #102).

Optional tools (``web_search_*`` / ``image_gen_*``) are NOT in ``SEED_TOOLS``, so
to make a new thread inherit a picked backend by default it must be written into
an explicit ``default_thread_tools`` list: core seed plus the user's picks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import WizardState


def core_seed_tool_names() -> list[str]:
    """The seed tools every new thread's default set starts with.

    Delegates to the canonical ``tools.core_seed_tool_names`` (shared with the
    backend's own profile seeding) so an admin seeded at init matches a
    normally-migrated user for the core portion by construction. Imported
    lazily to keep the setup package importable without the heavy tools
    package (the wizard chrome must load fast).
    """
    from ..tools import core_seed_tool_names as _core_seed_tool_names

    return _core_seed_tool_names()


def kept_core_tool_names(state: "WizardState") -> list[str]:
    """The seed tools the operator kept on the core-tools screen, in seed order.

    Same semantics as the family picks: ``extras["core_tools"]`` ABSENT means
    no decision (a non-interactive run, a skipped step, an undemoted install
    on reconfigure), so the full seed, including any tool promoted into it
    later; a present list is the kept set, filtered to what is still a seed
    tool (a name that left the seed is dropped, never resurrected).
    """
    core = core_seed_tool_names()
    kept = state.extras.get("core_tools")
    if not isinstance(kept, list):
        return list(core)
    keep = {str(name) for name in kept}
    return [name for name in core if name in keep]


def declined_core_tool_names(state: "WizardState") -> list[str]:
    """Seed tools the operator unticked, in seed order (empty when none or no
    decision): what finalize records as ``NYMERIA_INIT_DECLINED_CORE_TOOLS``."""
    kept = set(kept_core_tool_names(state))
    return [name for name in core_seed_tool_names() if name not in kept]


def core_set_label(state: "WizardState") -> str:
    """How the review screen and finalize name the core part of the list."""
    dropped = len(declined_core_tool_names(state))
    return f"core set minus {dropped} unticked" if dropped else "core set"


def default_thread_tools_for_state(
    state: "WizardState", *, in_docker: bool | None = None
) -> list[str]:
    """Explicit ``default_thread_tools`` to seed: kept core plus picked family members.

    Order-preserving dedup, the kept core tools first then the init-chosen
    ``web_search_*`` / ``fetch_url_*`` / ``image_gen_*`` names, then this OS's
    platform defaults (``tools.platform_default_tool_names``) unless the
    profile is seeded inside a Docker container (``in_docker``, by default
    read from the chosen hosting), which runs Linux whatever the host is.
    Same semantics as the core picks: ``extras["platform_tools"]`` ABSENT
    means no decision (a first run), so all of them; present (hydrated from
    an existing profile on reconfigure) is the kept set, so a removed one is
    never re-added.
    """
    from ..onboarding import HostingOption
    from ..tools import platform_default_tool_names
    from .steps.placeholders import seeded_tool_names

    if in_docker is None:
        in_docker = state.hosting is HostingOption.DOCKER
    names = kept_core_tool_names(state)
    platform = [] if in_docker else platform_default_tool_names()
    kept_platform = state.extras.get("platform_tools")
    if isinstance(kept_platform, list):
        keep = {str(name) for name in kept_platform}
        platform = [name for name in platform if name in keep]
    for name in [*seeded_tool_names(state), *platform]:
        if name not in names:
            names.append(name)
    # Reconfigure: re-append any user-added tools captured during hydration so a
    # profile update never silently drops tools that are neither core nor a known
    # init family member. Empty on first-run.
    for name in getattr(state, "unmanaged_tools", []) or []:
        if name not in names:
            names.append(name)
    return names


def docker_init_seed_env(state: "WizardState") -> dict[str, str]:
    """Env vars that carry the bootstrap admin's picks into a Docker container.

    The Docker single-container shape owns its `/data` volume, so finalize cannot
    seed the bootstrap profile on the host the way local/service hosting does
    (`finalize.seed_bootstrap_profile`). Instead the picks ride in `.env.docker`
    as two name-list env vars the container reads once on first boot (see
    ``config/init_seed_env.py`` for the contract and the container-side readers).

    Returns ONLY the vars that DIFFER from the backend's own first-boot defaults
    (``fresh_default_thread_tool_names()`` for tools, since 2026-08-30 the
    container's no-carrier seeding includes the keyless web defaults;
    ``DEFAULT_GLOBAL_SKILLS`` for skills), so the container's normal seeding
    and default-skill migrations run unchanged where they agree. An explicit
    empty family pick (e.g. ``--web-search none``) therefore WRITES the
    carrier: absence of the search tool is a deviation from the container's
    own default and must override it. Since 2026-08-30 the wizard's default-checked
    kits DERIVE from the backend constant (``default_checked_skill_kits``),
    so a no-picks install writes NO skills carrier by construction; the
    carrier appears only when the user unticks or adds kits. When a var is
    written it holds the exact list `seed_bootstrap_profile` would have
    written on the host, keeping the two seeding paths in agreement.
    """
    from ..config.init_seed_env import (
        INIT_DEFAULT_THREAD_TOOLS_ENV,
        INIT_ENABLED_GLOBAL_SKILLS_ENV,
        format_init_name_list,
    )
    from ..core.user_profile import DEFAULT_GLOBAL_SKILLS
    from ..tools import fresh_default_thread_tool_names, platform_default_tool_names

    out: dict[str, str] = {}
    tools = default_thread_tools_for_state(state, in_docker=True)
    # The container's own default, as it computes it: the host's platform
    # tools (powershell_execute on a Windows host) are not the container's.
    host_only = set(platform_default_tool_names())
    container_default = [
        name for name in fresh_default_thread_tool_names() if name not in host_only
    ]
    if tools != container_default:
        out[INIT_DEFAULT_THREAD_TOOLS_ENV] = format_init_name_list(tools)
    skills = selected_global_skills_for_state(state)
    if skills != DEFAULT_GLOBAL_SKILLS:
        out[INIT_ENABLED_GLOBAL_SKILLS_ENV] = format_init_name_list(skills)
    return out


def selected_global_skills_for_state(state: "WizardState") -> list[str]:
    """``enabled_global_skills`` to seed: the guidance skills plus the
    init-chosen capability kits.

    The guidance skills (``DEFAULT_GLOBAL_GUIDANCE_SKILLS``: self-improve and
    nymeria-resources, text-only, never offered in the kit multi-select) are
    always included; the chosen kits follow. Order-preserving dedup, guidance
    first, so a no-picks run reproduces ``DEFAULT_GLOBAL_SKILLS`` exactly
    (order included, see ``docker_init_seed_env``).
    """
    from ..core.user_profile import DEFAULT_GLOBAL_GUIDANCE_SKILLS
    from .steps.placeholders import seeded_global_skills

    names = list(DEFAULT_GLOBAL_GUIDANCE_SKILLS)
    for name in seeded_global_skills(state):
        if name not in names:
            names.append(name)
    # Reconfigure: skills that are neither guidance nor a kit (installed or
    # written after init) survive the rewrite. Empty on a first run.
    for name in getattr(state, "unmanaged_skills", []) or []:
        if name not in names:
            names.append(name)
    return names


__all__ = [
    "core_seed_tool_names",
    "default_thread_tools_for_state",
    "kept_core_tool_names",
    "declined_core_tool_names",
    "core_set_label",
    "selected_global_skills_for_state",
    "docker_init_seed_env",
]
