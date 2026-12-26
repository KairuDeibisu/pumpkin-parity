//! Parity: `/compare` starts a personal Fabric 26.4 copy of the SMP through parityd and sends the
//! player there through the Parity Velocity proxy.

use std::{
    env,
    sync::Mutex,
    time::{Duration, Instant},
};

use pumpkin_plugin_api::{
    Context, Player, Plugin, PluginMetadata, Server,
    command::{
        Arg, ArgumentType, Command, CommandError, CommandNode, CommandSender, ConsumedArgs,
        StringType,
    },
    commands::CommandHandler,
    permission::{Permission, PermissionDefault},
    text::TextComponent,
    uuid,
};
use serde_json::{Value, json};
use wasip3::http::{
    client,
    types::{Fields, Request as HttpRequest, RequestOptions, Scheme},
};

const USE: &str = "parity:command.compare";
const PARITYD: &str = "127.0.0.1:8795";
const COMPARE_HOST: &str = "compare.pumpkin.toolbelts.org";
const COMPARE_PORT: u16 = 25565;
const READY_TIMEOUT: Duration = Duration::from_secs(240);

/// Players waiting for a compare server to become ready: (player uuid, owner uuid, deadline).
static PENDING: Mutex<Vec<(String, String, Instant)>> = Mutex::new(Vec::new());

fn pending() -> std::sync::MutexGuard<'static, Vec<(String, String, Instant)>> {
    PENDING.lock().unwrap_or_else(|e| e.into_inner())
}

fn id(player: &Player) -> String {
    uuid::to_string(player.get_id())
}

fn msg(player: &Player, text: &str) {
    player.send_system_message(TextComponent::from_legacy_string(text), false);
}

fn fail(text: &str) -> Result<i32, CommandError> {
    Err(CommandError::CommandFailed(TextComponent::text(text)))
}

fn player_only(sender: &CommandSender) -> Result<Player, CommandError> {
    sender.as_player().ok_or_else(|| {
        CommandError::CommandFailed(TextComponent::text("This command requires a player."))
    })
}

fn java_only(player: &Player) -> Result<(), CommandError> {
    if player.as_bedrock().is_some() {
        return Err(CommandError::CommandFailed(TextComponent::text(
            "Compare servers are Java only.",
        )));
    }
    Ok(())
}

fn arg(args: &ConsumedArgs, name: &str) -> Option<String> {
    match args.get_value(name) {
        Arg::Simple(s) if !s.is_empty() => Some(s),
        _ => None,
    }
}

// ---- HTTP ----

async fn request(
    scheme: Scheme,
    host: &str,
    path: &str,
    headers: &[(&str, String)],
    body: Option<Vec<u8>>,
) -> Result<(u16, Vec<u8>), ()> {
    let headers = headers
        .iter()
        .map(|(k, v)| (k.to_string(), v.as_bytes().to_vec()))
        .collect::<Vec<_>>();
    let fields = Fields::from_list(&headers).map_err(|_| ())?;
    let options = RequestOptions::new();
    options
        .set_connect_timeout(Some(3_000_000_000))
        .map_err(|_| ())?;
    options
        .set_first_byte_timeout(Some(10_000_000_000))
        .map_err(|_| ())?;
    options
        .set_between_bytes_timeout(Some(5_000_000_000))
        .map_err(|_| ())?;
    let (trailers, trailers_rx) = wasip3::wit_future::new(|| Ok(None));
    drop(trailers);
    let (mut body_tx, body_rx) = wasip3::wit_stream::new::<u8>();
    let has_body = body.is_some();
    let (req, _) = HttpRequest::new(
        fields,
        has_body.then_some(body_rx),
        trailers_rx,
        Some(options),
    );
    req.set_method(&if has_body {
        wasip3::http::types::Method::Post
    } else {
        wasip3::http::types::Method::Get
    })?;
    req.set_scheme(Some(&scheme))?;
    req.set_authority(Some(host))?;
    req.set_path_with_query(Some(path))?;
    let write = async move {
        if let Some(bytes) = body {
            body_tx.write_all(bytes).await;
        }
        drop(body_tx);
    };
    let (resp, ()) = futures::join!(client::send(req), write);
    let resp = resp.map_err(|_| ())?;
    let status = resp.get_status_code();
    let (result, input) = wasip3::wit_future::new(|| Ok(()));
    drop(result);
    let (mut stream, trailers) = wasip3::http::types::Response::consume_body(resp, input);
    let mut out = Vec::new();
    loop {
        let (read, chunk) = stream.read(Vec::with_capacity(4096)).await;
        out.extend(chunk);
        if out.len() > 256 * 1024 {
            return Err(());
        }
        match read {
            wasip3::wit_bindgen::StreamResult::Complete(_) => {}
            wasip3::wit_bindgen::StreamResult::Dropped => break,
            wasip3::wit_bindgen::StreamResult::Cancelled => return Err(()),
        }
    }
    trailers.await.map_err(|_| ())?;
    Ok((status, out))
}

/// Calls parityd; returns Ok(json) on 200, Err(error code) otherwise.
async fn api(path: &str, body: Value) -> Result<Value, String> {
    let token = env::var("PARITY_TOKEN").map_err(|_| "not_configured".to_string())?;
    let (status, bytes) = request(
        Scheme::Http,
        PARITYD,
        path,
        &[
            ("authorization", format!("Bearer {token}")),
            ("content-type", "application/json".into()),
        ],
        Some(body.to_string().into_bytes()),
    )
    .await
    .map_err(|_| "unreachable".to_string())?;
    let value: Value = serde_json::from_slice(&bytes).map_err(|_| "bad_response".to_string())?;
    if status == 200 {
        Ok(value)
    } else {
        Err(value["error"].as_str().unwrap_or("error").to_string())
    }
}

fn explain(code: &str) -> String {
    match code {
        "no_server" => "That player doesn't have a compare server.".into(),
        "not_invited" => "You aren't invited to that compare server.".into(),
        "full" => "All compare servers are in use. Try again later.".into(),
        "cannot_kick_owner" => "You can't kick yourself. Use /compare stop to close it.".into(),
        "unreachable" | "not_configured" => "Parity is unavailable right now.".into(),
        other => format!("Parity error: {other}"),
    }
}

/// Java profile lookup for players who are not online on the SMP.
async fn mojang_uuid(name: &str) -> Option<String> {
    if !name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
        || !(3..=16).contains(&name.len())
    {
        return None;
    }
    let (status, bytes) = request(
        Scheme::Https,
        "api.mojang.com",
        &format!("/users/profiles/minecraft/{name}"),
        &[],
        None,
    )
    .await
    .ok()?;
    if status != 200 {
        return None;
    }
    let raw = serde_json::from_slice::<Value>(&bytes).ok()?["id"]
        .as_str()?
        .to_string();
    (raw.len() == 32).then(|| {
        format!(
            "{}-{}-{}-{}-{}",
            &raw[0..8],
            &raw[8..12],
            &raw[12..16],
            &raw[16..20],
            &raw[20..]
        )
    })
}

fn queue_transfer(player: &str, owner: &str) {
    let mut list = pending();
    list.retain(|(p, _, _)| p != player);
    list.push((
        player.to_string(),
        owner.to_string(),
        Instant::now() + READY_TIMEOUT,
    ));
}

async fn send_to_compare(player: &Player) {
    if !player
        .transfer(COMPARE_HOST.to_string(), COMPARE_PORT)
        .await
    {
        msg(player, "§cCouldn't send you to the compare server.");
    }
}

// ---- commands ----

struct Start;
impl CommandHandler for Start {
    async fn handle(
        &self,
        sender: CommandSender,
        server: Server,
        _args: ConsumedArgs,
    ) -> Result<i32, CommandError> {
        let player = player_only(&sender)?;
        java_only(&player)?;
        let me = id(&player);
        let check = api("/check", json!({ "owner": me }))
            .await
            .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        match check["result"].as_str() {
            Some("cooldown") => {
                let mins = check["retry_after"].as_u64().unwrap_or(60).div_ceil(60);
                return fail(&format!(
                    "You can start another compare server in {mins} minute(s)."
                ));
            }
            Some("full") => return fail(&explain("full")),
            Some("ok") => {
                msg(&player, "§7Saving the world for your compare server...");
                if let Err(e) = server.save_all().await {
                    return fail(&format!("Couldn't save the world: {e}"));
                }
            }
            _ => {}
        }
        let result = api(
            "/compare",
            json!({ "owner": me, "name": player.get_name() }),
        )
        .await
        .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        if result["state"] == "ready" {
            msg(&player, "§aSending you to your compare server.");
            send_to_compare(&player).await;
        } else {
            msg(
                &player,
                "§eStarting your compare server. You'll be sent there when it's ready (about a minute).",
            );
            queue_transfer(&me, &me);
        }
        Ok(1)
    }
}

struct Invite;
impl CommandHandler for Invite {
    async fn handle(
        &self,
        sender: CommandSender,
        server: Server,
        args: ConsumedArgs,
    ) -> Result<i32, CommandError> {
        let player = player_only(&sender)?;
        let Some(name) = arg(&args, "player") else {
            return fail("Usage: /compare invite <player>");
        };
        let target = match server.get_player_by_name(&name) {
            Some(online) => {
                if online.as_bedrock().is_some() {
                    return fail(
                        "Compare servers are Java only, so Bedrock players can't be invited.",
                    );
                }
                Some((id(&online), online.get_name()))
            }
            None => mojang_uuid(&name).await.map(|u| (u, name.clone())),
        };
        let Some((target_id, target_name)) = target else {
            return fail(&format!("No Java player named {name}."));
        };
        if target_id == id(&player) {
            return fail("You can't invite yourself.");
        }
        api(
            "/invite",
            json!({ "owner": id(&player), "player": target_id, "name": target_name }),
        )
        .await
        .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        msg(
            &player,
            &format!("§a{target_name} can now join your compare server."),
        );
        Ok(1)
    }
}

struct Join;
impl CommandHandler for Join {
    async fn handle(
        &self,
        sender: CommandSender,
        server: Server,
        args: ConsumedArgs,
    ) -> Result<i32, CommandError> {
        let player = player_only(&sender)?;
        java_only(&player)?;
        let Some(name) = arg(&args, "owner") else {
            return fail("Usage: /compare join <owner>");
        };
        let invites = api("/invites", json!({ "player": id(&player) }))
            .await
            .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        let owner = invites["owners"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|o| {
                o["name"]
                    .as_str()
                    .is_some_and(|n| n.eq_ignore_ascii_case(&name))
            })
            .and_then(|o| o["owner"].as_str().map(str::to_string));
        let _ = server;
        let Some(owner) = owner else {
            return fail(&format!("You aren't invited to {name}'s compare server."));
        };
        let result = api("/join", json!({ "player": id(&player), "owner": owner }))
            .await
            .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        if result["state"] == "ready" {
            msg(
                &player,
                &format!("§aSending you to {name}'s compare server."),
            );
            send_to_compare(&player).await;
        } else {
            msg(
                &player,
                &format!(
                    "§e{name}'s compare server is still starting. You'll be sent there when it's ready."
                ),
            );
            queue_transfer(&id(&player), &owner);
        }
        Ok(1)
    }
}

struct Kick;
impl CommandHandler for Kick {
    async fn handle(
        &self,
        sender: CommandSender,
        _server: Server,
        args: ConsumedArgs,
    ) -> Result<i32, CommandError> {
        let player = player_only(&sender)?;
        let Some(name) = arg(&args, "player") else {
            return fail("Usage: /compare kick <player>");
        };
        let status = api("/status", json!({ "owner": id(&player) }))
            .await
            .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        if status["state"] == "none" {
            return fail("You don't have a compare server.");
        }
        let target = status["names"]
            .as_object()
            .into_iter()
            .flatten()
            .find(|(_, n)| n.as_str().is_some_and(|n| n.eq_ignore_ascii_case(&name)))
            .map(|(u, _)| u.clone());
        let Some(target) = target else {
            return fail(&format!("{name} isn't invited to your compare server."));
        };
        api("/kick", json!({ "owner": id(&player), "player": target }))
            .await
            .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        msg(
            &player,
            &format!("§a{name} was removed from your compare server."),
        );
        Ok(1)
    }
}

struct Stop;
impl CommandHandler for Stop {
    async fn handle(
        &self,
        sender: CommandSender,
        _server: Server,
        _args: ConsumedArgs,
    ) -> Result<i32, CommandError> {
        let player = player_only(&sender)?;
        api("/stop", json!({ "owner": id(&player) }))
            .await
            .map_err(|e| CommandError::CommandFailed(TextComponent::text(&explain(&e))))?;
        let me = id(&player);
        pending().retain(|(_, owner, _)| *owner != me);
        msg(&player, "§eYour compare server is closing.");
        Ok(1)
    }
}

// ---- background: deliver invites and send waiting players once their server is ready ----

async fn tick(server: Server) {
    if let Ok(result) = api("/notices", json!({})).await {
        for notice in result["notices"].as_array().into_iter().flatten() {
            let (Some(player), Some(owner_name)) =
                (notice["player"].as_str(), notice["owner_name"].as_str())
            else {
                continue;
            };
            let Some(uid) = uuid::parse(player) else {
                continue;
            };
            if let Some(online) = server.get_player_by_uuid(uid) {
                let text = TextComponent::from_legacy_string(&format!(
                    "§e{owner_name} invited you to their compare server. "
                ));
                let button = TextComponent::from_legacy_string("§a§l[Join]")
                    .click_run_command(&format!("/compare join {owner_name}"))
                    .hover_show_text(TextComponent::text("Go to their compare server"));
                online.send_system_message(text.add_child(button), false);
            }
        }
    }
    let waiting = pending().clone();
    for (player, owner, deadline) in waiting {
        let Some(uid) = uuid::parse(&player) else {
            continue;
        };
        let Some(online) = server.get_player_by_uuid(uid) else {
            pending().retain(|(p, _, _)| *p != player);
            continue;
        };
        let state = api("/status", json!({ "owner": owner })).await.ok();
        let state = state
            .as_ref()
            .and_then(|s| s["state"].as_str())
            .unwrap_or("none")
            .to_string();
        if state == "ready" {
            pending().retain(|(p, _, _)| *p != player);
            msg(
                &online,
                "§aYour compare server is ready. Sending you there.",
            );
            send_to_compare(&online).await;
        } else if state == "none" || Instant::now() > deadline {
            pending().retain(|(p, _, _)| *p != player);
            msg(
                &online,
                "§cThe compare server didn't start. Try /compare again.",
            );
        }
    }
}

struct Parity;
impl Plugin for Parity {
    fn new() -> Self {
        Self
    }
    fn metadata(&self) -> PluginMetadata {
        PluginMetadata {
            name: "parity".into(),
            version: env!("CARGO_PKG_VERSION").into(),
            authors: vec!["Toolbelts".into()],
            description: "Personal Fabric 26.4 compare servers from a copy of the SMP".into(),
            dependencies: vec![],
            permissions: vec!["http.outbound".into(), "sys.env.PARITY_TOKEN".into()],
        }
    }
    async fn on_load(&self, context: Context) -> pumpkin_plugin_api::Result<()> {
        context.register_permission(&Permission {
            node: USE.into(),
            description: "Use /compare".into(),
            default: PermissionDefault::Allow,
            children: vec![],
        })?;
        let word = || ArgumentType::String(StringType::SingleWord);
        let compare = Command::new(
            &["compare".into()],
            "Start or join a vanilla compare server",
        )
        .execute(Start)
        .then(
            CommandNode::literal("invite")
                .then(CommandNode::argument("player", &word()).execute(Invite)),
        )
        .then(
            CommandNode::literal("join")
                .then(CommandNode::argument("owner", &word()).execute(Join)),
        )
        .then(
            CommandNode::literal("kick")
                .then(CommandNode::argument("player", &word()).execute(Kick)),
        )
        .then(CommandNode::literal("stop").execute(Stop));
        context.register_command(compare, USE.to_owned()).await;
        pumpkin_plugin_api::scheduler::schedule_repeating_task(40, 40, |server| tick(server));
        Ok(())
    }
}

pumpkin_plugin_api::register_plugin!(Parity);
