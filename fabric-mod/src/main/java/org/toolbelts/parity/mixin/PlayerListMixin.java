package org.toolbelts.parity.mixin;

import net.minecraft.network.Connection;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.network.CommonListenerCookie;
import net.minecraft.server.players.NameAndId;
import net.minecraft.server.players.PlayerList;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Velocity only lets the owner and invitees reach a compare server, so everyone who joins is
 * made an operator at the server's op-permission-level (2).
 */
@Mixin(PlayerList.class)
public abstract class PlayerListMixin {
    @Shadow
    public abstract void op(NameAndId nameAndId);

    @Shadow
    public abstract boolean isOp(NameAndId nameAndId);

    @Inject(method = "placeNewPlayer", at = @At("TAIL"))
    private void parity$opOnJoin(Connection connection, ServerPlayer player, CommonListenerCookie cookie, CallbackInfo ci) {
        NameAndId id = player.nameAndId();
        if (!isOp(id)) {
            op(id);
        }
    }
}
