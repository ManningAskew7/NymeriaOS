//! The thread overview (`GET /threads/{id}/overview`), and the account's
//! while no thread is open (`GET /overview`, the same section shapes), as
//! the welcome panel's and the status bar's inputs: the Python client's
//! `header.py` `_snapshot_from_overview` and `_overview_flags`.
//!
//! The server fills a section it could not build with defaults and names it
//! in `section_errors`. Such a section counts as missing here, so its
//! defaults never show as real figures (deviation D59). A missing section, a
//! missing key and a key of the wrong type leave their field `None`. The bar
//! also takes the reasoning setting and the context figures, which the
//! Python client's bar does not show at startup (deviation D60).

use std::collections::BTreeMap;

use nym_core::event::JsonMap;
use nym_core::pytext::truthy;
use nym_core::text::one_line;
use serde_json::Value;

use crate::status::{Connection, ContextFigures, StatusInput, UsageFigures};
use crate::welcome::{
    AccountInfo, CallableInfo, LabelCount, SkillCounts, Starter, ThreadCounts, ToolCounts,
    UserInfo, WelcomeContext, WelcomeInfo,
};

/// The overview sections the panel and the bar read, borrowed from the
/// protocol's `Overview`. A thread's has no `starters`, and of `threads` only
/// the count of the others at work; the account's has both whole, and no
/// `thread`, `context`, `config_summary` or `callable`. What feeds neither
/// the panel nor the bar has no field.
#[derive(Clone, Copy, Debug)]
pub struct OverviewSections<'a> {
    pub thread: &'a JsonMap,
    pub context: &'a JsonMap,
    pub config_summary: &'a JsonMap,
    pub llm: &'a JsonMap,
    pub callable: &'a JsonMap,
    pub tools: &'a JsonMap,
    pub skills: &'a JsonMap,
    pub todos: &'a JsonMap,
    pub triggers: &'a JsonMap,
    pub user: &'a JsonMap,
    pub threads: &'a JsonMap,
    pub starters: &'a [JsonMap],
    pub section_errors: &'a BTreeMap<String, String>,
}

impl<'a> OverviewSections<'a> {
    /// `section` when it holds data the server built: not empty, and not
    /// named in `section_errors` under `error`, the server's name for its
    /// failure (`config` for `config_summary`).
    fn usable(&self, section: &'a JsonMap, error: &str) -> Option<&'a JsonMap> {
        (!section.is_empty() && !self.section_errors.contains_key(error)).then_some(section)
    }

    fn model(&self) -> Option<String> {
        self.usable(self.llm, "llm")
            .and_then(|llm| string(llm, "model"))
            .or_else(|| {
                self.usable(self.context, "context")
                    .and_then(|ctx| string(ctx, "model"))
            })
    }

    /// The starter for `new_thread`: always the same one for one id, and
    /// ids are drawn at random, so launches go through all of them. One
    /// whose question or prompt would show nothing is never drawn.
    fn starter(&self, new_thread: &str) -> Option<Starter> {
        let shown = |starter: &JsonMap, key: &str| {
            string(starter, key).filter(|text| !one_line(text).is_empty())
        };
        let usable: Vec<Starter> = self
            .starters
            .iter()
            .filter_map(|starter| {
                Some(Starter {
                    question: shown(starter, "question")?,
                    prompt: shown(starter, "prompt")?,
                })
            })
            .collect();
        let drawn = new_thread.bytes().fold(0_u32, |hash, byte| {
            hash.wrapping_mul(31).wrapping_add(u32::from(byte))
        });
        let count = u32::try_from(usable.len()).unwrap_or(u32::MAX);
        let index = drawn.checked_rem(count)?;
        usable.into_iter().nth(index as usize)
    }
}

impl WelcomeInfo {
    /// The panel's facts from the overview, as the Python client derives
    /// them, plus what the overview cannot know: the open thread's id, the
    /// backend address as the user should see it (empty for a local
    /// backend) and the health check's verdict.
    #[must_use]
    pub fn from_overview(
        overview: &OverviewSections<'_>,
        thread_id: &str,
        backend_url: &str,
        connection: Connection,
    ) -> Self {
        let thread = overview.usable(overview.thread, "thread");
        let llm = overview.usable(overview.llm, "llm");
        let callable = overview.usable(overview.callable, "callable");
        let tools = overview.usable(overview.tools, "tools");
        let skills = overview.usable(overview.skills, "skills");
        Self {
            thread_id: thread_id.to_owned(),
            title: thread.and_then(|thread| string(thread, "title")),
            platform: thread.and_then(|thread| string(thread, "platform")),
            pinned: thread.is_some_and(|thread| on(thread, "pinned")),
            callable: callable
                .filter(|callable| on(callable, "enabled"))
                .map(|callable| CallableInfo {
                    name: string(callable, "name").unwrap_or_default(),
                    team: team(callable).unwrap_or_default(),
                }),
            provider: llm.and_then(|llm| first_string(llm, &["provider_label", "provider"])),
            api_mode: llm.and_then(|llm| first_string(llm, &["api_mode_label", "api_mode"])),
            model: overview.model(),
            thinking: llm.and_then(|llm| string(llm, "thinking_label")),
            context: overview
                .usable(overview.context, "context")
                .map(WelcomeContext::from_stats),
            tools: tools.and_then(|tools| {
                Some(ToolCounts {
                    builtin: count(tools, "effective_builtin_count")?,
                    mcp: count(tools, "effective_mcp_count")?,
                    callable: count(tools, "effective_callable_count")?,
                })
            }),
            skills: skills.and_then(|skills| {
                Some(SkillCounts {
                    skills: count(skills, "active_skill_count")?,
                    kits: count(skills, "active_skill_kit_count")?,
                })
            }),
            todos: overview
                .usable(overview.todos, "todos")
                .and_then(|todos| label_count(todos, "active_count")),
            triggers: overview
                .usable(overview.triggers, "triggers")
                .and_then(|triggers| label_count(triggers, "enabled_count")),
            user: overview.usable(overview.user, "user").and_then(|user| {
                let name = first_string(user, &["display_name", "id"]);
                let role = string(user, "role");
                (name.is_some() || role.is_some()).then(|| UserInfo {
                    name: name.unwrap_or_default(),
                    role: role.unwrap_or_default(),
                })
            }),
            backend_url: backend_url.to_owned(),
            connection,
            flags: flags(overview.usable(overview.config_summary, "config"), callable),
            failures: overview.section_errors.keys().cloned().collect(),
            account: None,
        }
    }

    /// The panel's facts while no thread is open, from the account's
    /// overview: what a new thread would start with, and the account as a
    /// whole. `new_thread`: the id the first message will create a thread
    /// under, which draws the starter. `version`: the backend's own, as the
    /// health check gave it; empty when it gave none.
    #[must_use]
    pub fn from_account(
        overview: &OverviewSections<'_>,
        new_thread: &str,
        backend_url: &str,
        version: &str,
        connection: Connection,
    ) -> Self {
        let next_todo = overview
            .usable(overview.todos, "todos")
            .and_then(|todos| todos.get("next_scheduled_item"))
            .and_then(Value::as_object)
            .and_then(|todo| string(todo, "task"));
        let threads = overview
            .usable(overview.threads, "threads")
            .and_then(|threads| {
                Some(ThreadCounts {
                    total: count(threads, "total_count")?,
                    working: count(threads, "working_count").unwrap_or_default(),
                })
            });
        Self {
            account: Some(AccountInfo {
                threads,
                next_todo,
                version: version.to_owned(),
                starter: overview.starter(new_thread),
            }),
            ..Self::from_overview(overview, "", backend_url, connection)
        }
    }
}

impl StatusInput {
    /// The bar's facts that come from the overview: the thread's title, the
    /// model, the reasoning setting as `/think` labels it, the context
    /// figures, and how many other threads are active. Everything the session
    /// knows instead (activity, notice, queue, connection, working directory,
    /// last turn, scripts, what to call a thread without a title) is left for
    /// the caller, and so are the rate and the price: they describe a turn,
    /// and the bar shows them only for a turn this session saw.
    #[must_use]
    pub fn from_overview(overview: &OverviewSections<'_>) -> Self {
        let context = overview.usable(overview.context, "context");
        Self {
            thread: overview
                .usable(overview.thread, "thread")
                .and_then(|thread| string(thread, "title")),
            model: overview.model(),
            reasoning: overview
                .usable(overview.llm, "llm")
                .and_then(|llm| string(llm, "thinking_label"))
                .and_then(|label| think_label(&label)),
            active_threads: overview
                .usable(overview.threads, "threads")
                .and_then(|threads| count(threads, "active_count")),
            usage: UsageFigures {
                context: context.map(ContextFigures::from_stats).unwrap_or_default(),
                ..UsageFigures::default()
            },
            ..Self::default()
        }
    }
}

/// The effort inside a server thinking label that names adaptive thinking
/// (`adaptive (high)` gives `high`, `adaptive` gives the empty string), or
/// `None` for any other label.
pub(crate) fn adaptive_effort(label: &str) -> Option<&str> {
    let label = label.trim();
    let rest = label
        .get(..8)
        .filter(|head| head.eq_ignore_ascii_case("adaptive"))
        .map(|_| &label[8..])?;
    let rest = rest.trim();
    let rest = rest.strip_prefix('(').unwrap_or(rest);
    Some(rest.strip_suffix(')').unwrap_or(rest).trim())
}

/// The label `/think` gives the same setting (`think high`, `think on` for
/// adaptive thinking at the model's own effort), nothing for `off`.
fn think_label(thinking: &str) -> Option<String> {
    let label = thinking.trim();
    if label.is_empty() || label.eq_ignore_ascii_case("off") {
        return None;
    }
    let effort = adaptive_effort(label).unwrap_or(label);
    Some(if effort.is_empty() {
        "think on".to_owned()
    } else {
        format!("think {effort}")
    })
}

/// Python's `_overview_flags`, in its order.
fn flags(config: Option<&JsonMap>, callable: Option<&JsonMap>) -> Vec<String> {
    let set = |key: &str| config.is_some_and(|config| on(config, key));
    let mut flags: Vec<String> = [
        ("instructions_present", "instructions"),
        ("system_prompt_override_present", "system prompt"),
        ("inject_todos_in_prompt", "TODOs"),
        ("inject_profile_in_prompt", "profile"),
    ]
    .into_iter()
    .filter(|(key, _)| set(key))
    .map(|(_, flag)| flag.to_owned())
    .collect();
    if let Some(callable) = callable.filter(|callable| on(callable, "enabled")) {
        let name = string(callable, "name").unwrap_or_else(|| "callable".to_owned());
        flags.push(format!("callable {name}"));
        flags.extend(team(callable).map(|team| format!("team {team}")));
    }
    if set("show_autonomous_prompts") {
        flags.push("autonomous prompts".to_owned());
    }
    if set("show_prompt_metadata") {
        flags.push("prompt metadata".to_owned());
    }
    let setting = |key: &str, default: &str| {
        config
            .and_then(|config| string(config, key))
            .filter(|value| value != default)
    };
    flags.extend(
        setting("telegram_autonomous_delivery", "full").map(|mode| format!("telegram {mode}")),
    );
    flags.extend(
        setting("in_app_notification_level", "notify_only")
            .map(|level| format!("notifications {level}")),
    );
    flags
}

fn team(callable: &JsonMap) -> Option<String> {
    first_string(callable, &["team_name", "team_id"])
}

/// A count and the first two labels (`first_labels`), as the todo and
/// trigger sections give them.
fn label_count(section: &JsonMap, key: &str) -> Option<LabelCount> {
    let labels = match section.get("first_labels") {
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(Value::as_str)
            .filter(|label| !label.is_empty())
            .take(2)
            .map(str::to_owned)
            .collect(),
        _ => Vec::new(),
    };
    Some(LabelCount {
        count: count(section, key)?,
        labels,
    })
}

/// A non-negative whole count (Python's `_int_or_zero`, but a missing or
/// non-numeric value is `None` rather than 0).
fn count(map: &JsonMap, key: &str) -> Option<i64> {
    map.get(key)
        .and_then(number)
        .map(|value| value.max(0.0).trunc() as i64)
}

/// A non-empty string value.
fn string(map: &JsonMap, key: &str) -> Option<String> {
    match map.get(key) {
        Some(Value::String(text)) if !text.is_empty() => Some(text.clone()),
        _ => None,
    }
}

/// The first of `keys` holding a non-empty string (Python's `a or b`).
fn first_string(map: &JsonMap, keys: &[&str]) -> Option<String> {
    keys.iter().find_map(|key| string(map, key))
}

fn on(map: &JsonMap, key: &str) -> bool {
    map.get(key).is_some_and(truthy)
}

/// A JSON number (never a boolean, as Python's readers skip `bool`).
pub(crate) fn number(value: &Value) -> Option<f64> {
    match value {
        Value::Number(number) => number.as_f64(),
        _ => None,
    }
}

/// The first of `keys` holding a number.
pub(crate) fn first_number(map: &JsonMap, keys: &[&str]) -> Option<f64> {
    keys.iter().find_map(|key| map.get(*key).and_then(number))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn think_labels_read_like_the_think_command() {
        assert_eq!(think_label("off"), None);
        assert_eq!(think_label(" OFF "), None);
        assert_eq!(think_label(""), None);
        assert_eq!(
            think_label("adaptive (high)").as_deref(),
            Some("think high")
        );
        assert_eq!(think_label("adaptive").as_deref(), Some("think on"));
        assert_eq!(think_label("xhigh").as_deref(), Some("think xhigh"));
        assert_eq!(think_label("adaptivé").as_deref(), Some("think adaptivé"));
    }
}
