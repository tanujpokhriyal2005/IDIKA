package org.fieldproof.ui.screens

import android.os.Build
import android.view.HapticFeedbackConstants
import androidx.activity.compose.BackHandler
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.CubicBezierEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.Spring
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.spring
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathMeasure
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.fieldproof.FieldproofApp
import org.fieldproof.R
import org.fieldproof.ui.Lucide
import org.fieldproof.ui.Navigator
import org.fieldproof.ui.Screen
import org.fieldproof.ui.components.FpButton
import org.fieldproof.ui.theme.Fp
import org.fieldproof.ui.theme.FpType
import kotlin.math.cos
import kotlin.math.sin

/**
 * Shown when a surveyor submits a stage (onboarding, payment request, or the
 * walk after planting). A green wave, a tick that draws itself with a short
 * vibration, then the live sending status: the data is sent by itself.
 */
@Composable
fun SuccessScreen(nav: Navigator, farmerId: String, stage: String) {
    val repo = FieldproofApp.instance.repo
    val s by repo.state.collectAsState()
    val reachable by repo.serverReachable.collectAsState()
    val f = s.farmers[farmerId]
    val view = LocalView.current

    fun leave() {
        nav.reset(Screen.Home)
        if (stage != "onboarding") nav.push(Screen.Plan(farmerId))
    }
    BackHandler { leave() }

    val wave = remember { Animatable(0f) }
    val halo = remember { Animatable(0f) }
    val disc = remember { Animatable(0f) }
    val tick = remember { Animatable(0f) }
    val rays = remember { Animatable(0f) }
    val texts = List(4) { remember { Animatable(0f) } }
    val ease = CubicBezierEasing(0.5f, 0f, 0.3f, 1f)
    LaunchedEffect(Unit) {
        launch { wave.animateTo(1f, tween(750, easing = ease)) }
        launch { delay(450); disc.animateTo(1f, spring(dampingRatio = 0.45f, stiffness = Spring.StiffnessMediumLow)) }
        launch { delay(500); halo.animateTo(1f, spring(dampingRatio = 0.55f, stiffness = Spring.StiffnessMediumLow)) }
        launch {
            delay(720)
            tick.animateTo(1f, tween(380, easing = CubicBezierEasing(0.3f, 0f, 0.2f, 1f)))
        }
        launch {
            delay(900)
            view.performHapticFeedback(if (Build.VERSION.SDK_INT >= 30) HapticFeedbackConstants.CONFIRM else HapticFeedbackConstants.VIRTUAL_KEY)
        }
        launch { delay(780); rays.animateTo(1f, tween(550, easing = LinearEasing)) }
        texts.forEachIndexed { i, a -> launch { delay(longArrayOf(950, 1050, 1200, 1300)[i]); a.animateTo(1f, tween(400)) } }
    }

    val title = stringResource(
        when (stage) { "payment" -> R.string.success_payment; "plantation" -> R.string.success_plantation; else -> R.string.success_onboarding },
    )
    // Live status of this farmer's data in the send queue.
    val queued = s.outbox.filter { it.farmerId == farmerId }
    val sent = queued.isEmpty()
    val offline = !sent && (reachable == false || queued.any { it.error != null })

    BoxWithConstraints(Modifier.fillMaxSize().background(Color.White)) {
        val maxR = (maxOf(maxWidth, maxHeight).value * 1.25f)
        // 1. The wave grows from the button to fill the screen, then pulls back.
        val w = wave.value
        val waveScale = if (w < 0.55f) w / 0.55f else 1f - (w - 0.55f) / 0.45f
        if (w in 0.001f..0.999f) {
            Box(
                Modifier.align(Alignment.BottomCenter).padding(bottom = 50.dp).size(60.dp)
                    .graphicsLayer { scaleX = waveScale * maxR / 30f; scaleY = waveScale * maxR / 30f }
                    .clip(CircleShape).background(Fp.Green),
            )
        }
        Column(
            Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding().padding(horizontal = 16.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Spacer(Modifier.weight(0.8f))
            Box(Modifier.size(150.dp), contentAlignment = Alignment.Center) {
                Box(Modifier.size(140.dp).graphicsLayer { scaleX = halo.value; scaleY = halo.value }.clip(CircleShape).background(Fp.GreenTint))
                Box(
                    Modifier.size(112.dp).graphicsLayer { scaleX = disc.value; scaleY = disc.value }.clip(CircleShape).background(Fp.Green),
                    contentAlignment = Alignment.Center,
                ) {
                    Canvas(Modifier.size(62.dp)) {
                        val p = Path().apply {
                            moveTo(size.width * 0.27f, size.height * 0.52f)
                            lineTo(size.width * 0.42f, size.height * 0.67f)
                            lineTo(size.width * 0.73f, size.height * 0.33f)
                        }
                        val m = PathMeasure().apply { setPath(p, false) }
                        val part = Path()
                        m.getSegment(0f, m.length * tick.value, part, true)
                        drawPath(part, Color.White, style = Stroke(width = size.width * 0.105f, cap = StrokeCap.Round, join = StrokeJoin.Round))
                    }
                }
                // Rays flash out once the tick is drawn.
                val r = rays.value
                if (r in 0.001f..0.999f) Canvas(Modifier.size(150.dp)) {
                    val c = Offset(size.width / 2, size.height / 2)
                    val unit = size.width / 150f
                    val dist = (62f + 30f * r) * unit
                    val len = (if (r < 0.5f) r * 2 else 1f - (r - 0.5f)) * 14f * unit
                    val alpha = if (r < 0.5f) 1f else 1f - (r - 0.5f) * 2
                    for (i in 0 until 12) {
                        val a = Math.toRadians(i * 30.0 - 90).toFloat()
                        val dir = Offset(cos(a), sin(a))
                        val col = if (i % 2 == 0) Fp.Green else Color(0xFFE8A33D)
                        drawLine(col.copy(alpha = alpha), c + dir * dist, c + dir * (dist + len), strokeWidth = 4f * unit, cap = StrokeCap.Round)
                    }
                }
            }
            Spacer(Modifier.height(26.dp))
            Text(
                title, style = FpType.Title.copy(fontSize = 24.sp, fontWeight = FontWeight.Bold), textAlign = TextAlign.Center,
                modifier = Modifier.rise(texts[0].value),
            )
            if (f != null) {
                Spacer(Modifier.height(6.dp))
                Text(f.fullName, style = FpType.Body.copy(fontWeight = FontWeight.SemiBold), textAlign = TextAlign.Center, modifier = Modifier.rise(texts[1].value))
                if (f.code.isNotEmpty()) {
                    Text(stringResource(R.string.success_farmer_id, f.code), style = FpType.Secondary.copy(fontSize = 14.sp), modifier = Modifier.rise(texts[1].value))
                }
            }
            Spacer(Modifier.height(22.dp))
            StatusPill(sent, offline, Modifier.rise(texts[2].value))
            Spacer(Modifier.weight(1f))
            FpButton(
                stringResource(if (stage == "onboarding") R.string.back_to_home else R.string.back_to_farmer),
                onClick = { leave() },
                modifier = Modifier.padding(bottom = 16.dp).rise(texts[3].value),
            )
        }
    }
}

private fun Modifier.rise(v: Float) = graphicsLayer { alpha = v; translationY = (1f - v) * 30f }

@Composable
private fun StatusPill(sent: Boolean, offline: Boolean, modifier: Modifier) {
    val bg = if (offline) Fp.AmberLight else Fp.GreenTint
    val fg = if (offline) Color(0xFF92400E) else Color(0xFF1F6B35)
    Row(
        modifier.clip(RoundedCornerShape(99.dp)).background(bg).padding(start = 10.dp, end = 14.dp, top = 7.dp, bottom = 7.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        when {
            sent -> Box(Modifier.size(18.dp).clip(CircleShape).background(Fp.Green), contentAlignment = Alignment.Center) {
                Icon(Lucide.Check, null, tint = Color.White, modifier = Modifier.size(12.dp))
            }
            offline -> Icon(Lucide.Hourglass, null, tint = fg, modifier = Modifier.size(16.dp))
            else -> {
                val t = rememberInfiniteTransition(label = "spin")
                val deg by t.animateFloat(0f, 360f, infiniteRepeatable(tween(800, easing = LinearEasing)), label = "deg")
                Canvas(Modifier.size(16.dp).graphicsLayer { rotationZ = deg }) {
                    drawArc(fg, 0f, 270f, false, style = Stroke(width = size.width * 0.16f, cap = StrokeCap.Round))
                }
            }
        }
        Text(
            stringResource(if (sent) R.string.success_sent else if (offline) R.string.success_offline else R.string.success_sending),
            style = FpType.Small.copy(color = fg, fontWeight = FontWeight.SemiBold, fontSize = 14.sp),
        )
    }
}
