package org.toolbelts.parity;

import com.google.gson.Gson;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.inject.Inject;
import com.velocitypowered.api.command.SimpleCommand;
import com.velocitypowered.api.event.Subscribe;
import com.velocitypowered.api.event.player.PlayerChooseInitialServerEvent;
import com.velocitypowered.api.event.proxy.ProxyInitializeEvent;
import com.velocitypowered.api.plugin.Plugin;
import com.velocitypowered.api.proxy.Player;
import com.velocitypowered.api.proxy.ProxyServer;
import com.velocitypowered.api.proxy.server.RegisteredServer;
import com.velocitypowered.api.proxy.server.ServerInfo;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import net.kyori.adventure.text.Component;
import net.kyori.adventure.text.format.NamedTextColor;
import org.slf4j.Logger;

@Plugin(id = "parity-velocity", name = "Parity Velocity", version = "0.1.0",
        description = "Routes players to their Parity compare server", authors = {"Toolbelts"})
public final class ParityVelocity {
    private static final String API = "http://127.0.0.1:8795";
    private static final InetSocketAddress SMP = InetSocketAddress.createUnresolved("pumpkin.toolbelts.org", 25575);
    private static final long IDLE_LIMIT = 30 * 60;
    private static final long LIFETIME = 45 * 60;
    private static final long[] WARN_AT = {40 * 60, 44 * 60, 44 * 60 + 50};
    private static final String[] WARN_TEXT = {"5 minutes", "1 minute", "10 seconds"};

    private final ProxyServer proxy;
    private final Logger logger;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(3)).build();
    private final Gson gson = new Gson();
    private final String token;

    /** Latest view from parityd, keyed by owner UUID. */
    private volatile Map<String, JsonObject> servers = Map.of();
    private volatile Map<String, String> selected = Map.of();
    private final Map<String, Long> idleSince = new ConcurrentHashMap<>();
    private final Map<String, Integer> warned = new ConcurrentHashMap<>();
    private final Map<String, Long> closingSince = new ConcurrentHashMap<>();

    @Inject
    public ParityVelocity(ProxyServer proxy, Logger logger) throws IOException {
        this.proxy = proxy;
        this.logger = logger;
        String env = Files.readString(Path.of("/etc/parity/parity.env"));
        this.token = env.lines().filter(l -> l.startsWith("PARITY_TOKEN="))
                .map(l -> l.substring("PARITY_TOKEN=".length()).trim()).findFirst()
                .orElseThrow(() -> new IOException("PARITY_TOKEN missing"));
    }

    @Subscribe
    public void onInit(ProxyInitializeEvent event) {
        var commands = proxy.getCommandManager();
        commands.register(commands.metaBuilder("smp").plugin(this).build(), new SmpCommand());
        commands.register(commands.metaBuilder("compare").plugin(this).build(), new CompareCommand());
        proxy.getScheduler().buildTask(this, this::tick).repeat(2, TimeUnit.SECONDS).schedule();
    }

    // ---- parityd API ----

    private JsonObject call(String path, JsonObject body) throws IOException, InterruptedException {
        HttpRequest request = HttpRequest.newBuilder(URI.create(API + path))
                .timeout(Duration.ofSeconds(5))
                .header("Authorization", "Bearer " + token)
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(gson.toJson(body)))
                .build();
        HttpResponse<String> response = http.send(request, HttpResponse.BodyHandlers.ofString());
        JsonObject json = gson.fromJson(response.body(), JsonObject.class);
        if (response.statusCode() != 200) {
            throw new ApiError(json.has("error") ? json.get("error").getAsString() : "http " + response.statusCode());
        }
        return json;
    }

    private static final class ApiError extends IOException {
        ApiError(String message) {
            super(message);
        }
    }

    private JsonObject obj(String... pairs) {
        JsonObject o = new JsonObject();
        for (int i = 0; i < pairs.length; i += 2) {
            o.addProperty(pairs[i], pairs[i + 1]);
        }
        return o;
    }

    private void refresh() throws IOException, InterruptedException {
        JsonObject result = call("/servers", new JsonObject());
        Map<String, JsonObject> next = new HashMap<>();
        for (JsonElement e : result.getAsJsonArray("servers")) {
            JsonObject s = e.getAsJsonObject();
            next.put(s.get("owner").getAsString(), s);
        }
        Map<String, String> sel = new HashMap<>();
        result.getAsJsonObject("selected").entrySet().forEach(en -> sel.put(en.getKey(), en.getValue().getAsString()));
        servers = next;
        selected = sel;
    }

    private static String serverName(JsonObject s) {
        return "parity-" + s.get("slot").getAsInt();
    }

    private static Set<String> allowed(JsonObject s) {
        Set<String> out = new HashSet<>();
        s.getAsJsonArray("allowed").forEach(e -> out.add(e.getAsString()));
        return out;
    }

    // ---- routing ----

    @Subscribe
    public void onChooseServer(PlayerChooseInitialServerEvent event) {
        Player player = event.getPlayer();
        try {
            refresh();
        } catch (Exception ex) {
            logger.warn("parityd unreachable: {}", ex.getMessage());
        }
        String id = player.getUniqueId().toString();
        String owner = selected.getOrDefault(id, id);
        JsonObject s = servers.get(owner);
        if (s == null || !allowed(s).contains(id)) {
            player.disconnect(Component.text("You don't have a compare server. Run /compare on the SMP.", NamedTextColor.RED));
            return;
        }
        if (!"ready".equals(s.get("state").getAsString())) {
            player.disconnect(Component.text("That compare server isn't ready yet. Run /compare on the SMP again in a moment.", NamedTextColor.YELLOW));
            return;
        }
        event.setInitialServer(register(s));
    }

    private RegisteredServer register(JsonObject s) {
        String name = serverName(s);
        return proxy.getServer(name).orElseGet(() -> proxy.registerServer(
                new ServerInfo(name, new InetSocketAddress("127.0.0.1", s.get("port").getAsInt()))));
    }

    private void sendToSmp(Player player, String why) {
        if (why != null) {
            player.sendMessage(Component.text(why, NamedTextColor.YELLOW));
        }
        player.transferToHost(SMP);
    }

    // ---- timers, kicks and cleanup (every 2 seconds) ----

    private void tick() {
        try {
            refresh();
        } catch (Exception ex) {
            logger.warn("parityd unreachable: {}", ex.getMessage());
            return;
        }
        long now = System.currentTimeMillis() / 1000;
        Set<String> live = new HashSet<>();
        for (JsonObject s : servers.values()) {
            String owner = s.get("owner").getAsString();
            String state = s.get("state").getAsString();
            String name = serverName(s);
            live.add(name);
            if (!state.equals("ready") && !state.equals("closing")) {
                continue;
            }
            RegisteredServer server = register(s);
            List<Player> players = new ArrayList<>(server.getPlayersConnected());
            Set<String> ok = allowed(s);
            for (Player p : players) {
                if (!ok.contains(p.getUniqueId().toString())) {
                    sendToSmp(p, "You were removed from this compare server.");
                }
            }
            long age = now - (long) s.get("created_at").getAsDouble();
            if (state.equals("closing") || age >= LIFETIME) {
                long since = closingSince.computeIfAbsent(owner, k -> now);
                if (since == now) {
                    players.forEach(p -> sendToSmp(p, "This compare server is closing. Sending you back to the SMP."));
                }
                if (players.isEmpty() || now - since >= 10) {
                    halt(owner);
                }
                continue;
            }
            int done = warned.getOrDefault(owner, 0);
            while (done < WARN_AT.length && age >= WARN_AT[done]) {
                Component text = Component.text("This compare server closes in " + WARN_TEXT[done] + ".", NamedTextColor.GOLD);
                players.forEach(p -> p.sendMessage(text));
                done++;
            }
            warned.put(owner, done);
            if (players.isEmpty()) {
                long idle = idleSince.computeIfAbsent(owner, k -> (long) s.get("created_at").getAsDouble());
                if (now - idle >= IDLE_LIMIT) {
                    halt(owner);
                }
            } else {
                idleSince.remove(owner);
            }
        }
        for (RegisteredServer server : proxy.getAllServers()) {
            String name = server.getServerInfo().getName();
            if (name.startsWith("parity-") && !live.contains(name)) {
                proxy.unregisterServer(server.getServerInfo());
            }
        }
        idleSince.keySet().retainAll(servers.keySet());
        warned.keySet().retainAll(servers.keySet());
        closingSince.keySet().retainAll(servers.keySet());
    }

    private void halt(String owner) {
        try {
            call("/halt", obj("owner", owner));
        } catch (Exception ex) {
            logger.warn("halt {} failed: {}", owner, ex.getMessage());
        }
    }

    // ---- commands ----

    private final class SmpCommand implements SimpleCommand {
        @Override
        public void execute(Invocation invocation) {
            if (invocation.source() instanceof Player player) {
                sendToSmp(player, "Sending you back to the SMP.");
            }
        }
    }

    private final class CompareCommand implements SimpleCommand {
        @Override
        public void execute(Invocation invocation) {
            if (!(invocation.source() instanceof Player player)) {
                return;
            }
            String[] args = invocation.arguments();
            String sub = args.length > 0 ? args[0].toLowerCase() : "";
            String me = player.getUniqueId().toString();
            proxy.getScheduler().buildTask(ParityVelocity.this, () -> {
                try {
                    switch (sub) {
                        case "invite" -> invite(player, me, args);
                        case "kick" -> kick(player, me, args);
                        case "stop" -> {
                            call("/stop", obj("owner", me));
                            reply(player, "Closing your compare server.", NamedTextColor.YELLOW);
                        }
                        default -> reply(player, "On a compare server: /smp, /compare invite <player>, /compare kick <player>, /compare stop", NamedTextColor.GRAY);
                    }
                } catch (ApiError err) {
                    reply(player, switch (err.getMessage()) {
                        case "no_server" -> "You don't have a compare server.";
                        case "cannot_kick_owner" -> "You can't kick yourself. Use /compare stop to close it.";
                        default -> "Parity error: " + err.getMessage();
                    }, NamedTextColor.RED);
                } catch (Exception ex) {
                    reply(player, "Parity is unavailable right now.", NamedTextColor.RED);
                    logger.warn("compare {} failed: {}", sub, ex.getMessage());
                }
            }).schedule();
        }

        @Override
        public List<String> suggest(Invocation invocation) {
            String[] args = invocation.arguments();
            if (args.length <= 1) {
                String prefix = args.length == 0 ? "" : args[0].toLowerCase();
                return List.of("invite", "kick", "stop").stream().filter(s -> s.startsWith(prefix)).toList();
            }
            return List.of();
        }
    }

    private void reply(Player player, String text, NamedTextColor color) {
        player.sendMessage(Component.text(text, color));
    }

    private void invite(Player player, String me, String[] args) throws Exception {
        if (args.length < 2) {
            reply(player, "Usage: /compare invite <player>", NamedTextColor.GRAY);
            return;
        }
        Optional<UUID> target = lookup(args[1]);
        if (target.isEmpty()) {
            reply(player, "No Java player named " + args[1] + ".", NamedTextColor.RED);
            return;
        }
        JsonObject s = call("/invite", obj("owner", me, "player", target.get().toString(), "name", args[1]));
        reply(player, args[1] + " can now join your compare server. They'll get a join link on the SMP.", NamedTextColor.GREEN);
        logger.info("{} invited {} to {}", player.getUsername(), args[1], serverName(s));
    }

    private void kick(Player player, String me, String[] args) throws Exception {
        if (args.length < 2) {
            reply(player, "Usage: /compare kick <player>", NamedTextColor.GRAY);
            return;
        }
        JsonObject s = servers.get(me);
        String target = null;
        if (s != null) {
            for (var e : s.getAsJsonObject("names").entrySet()) {
                if (e.getValue().getAsString().equalsIgnoreCase(args[1])) {
                    target = e.getKey();
                }
            }
        }
        if (target == null) {
            reply(player, args[1] + " isn't invited to your compare server.", NamedTextColor.RED);
            return;
        }
        call("/kick", obj("owner", me, "player", target));
        proxy.getPlayer(UUID.fromString(target)).ifPresent(p -> sendToSmp(p, "You were removed from this compare server."));
        reply(player, args[1] + " was removed from your compare server.", NamedTextColor.GREEN);
    }

    /** Online players first; otherwise Mojang's public profile lookup (Java accounts only). */
    private Optional<UUID> lookup(String name) throws IOException, InterruptedException {
        Optional<Player> online = proxy.getPlayer(name);
        if (online.isPresent()) {
            return Optional.of(online.get().getUniqueId());
        }
        if (!name.matches("[A-Za-z0-9_]{3,16}")) {
            return Optional.empty();
        }
        HttpRequest request = HttpRequest.newBuilder(URI.create("https://api.mojang.com/users/profiles/minecraft/" + name))
                .timeout(Duration.ofSeconds(5)).GET().build();
        HttpResponse<String> response = http.send(request, HttpResponse.BodyHandlers.ofString());
        if (response.statusCode() != 200) {
            return Optional.empty();
        }
        String raw = gson.fromJson(response.body(), JsonObject.class).get("id").getAsString();
        return Optional.of(UUID.fromString(raw.replaceFirst("(\\w{8})(\\w{4})(\\w{4})(\\w{4})(\\w{12})", "$1-$2-$3-$4-$5")));
    }
}
