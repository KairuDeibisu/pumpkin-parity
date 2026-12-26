package org.toolbelts.parity.mixin;

import net.minecraft.advancements.AdvancementHolder;
import net.minecraft.server.PlayerAdvancements;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

/** Compare servers never grant advancements; the SMP's advancement files are not copied. */
@Mixin(PlayerAdvancements.class)
public abstract class PlayerAdvancementsMixin {
    @Inject(method = "award", at = @At("HEAD"), cancellable = true)
    private void parity$blockAward(AdvancementHolder holder, String criterion, CallbackInfoReturnable<Boolean> cir) {
        cir.setReturnValue(false);
    }
}
