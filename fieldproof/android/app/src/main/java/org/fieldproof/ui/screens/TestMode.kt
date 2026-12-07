package org.fieldproof.ui.screens

import android.net.Uri
import android.widget.Toast
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.activity.result.PickVisualMediaRequest
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.fieldproof.photo.PhotoProcessing
import java.io.File
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.TextButton
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.fieldproof.ui.components.FpTextField
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch
import org.fieldproof.FieldproofApp
import org.fieldproof.R
import org.fieldproof.data.Farmer
import org.fieldproof.geo.Geo
import org.fieldproof.geo.LatLng
import org.fieldproof.ui.Lucide
import org.fieldproof.ui.Navigator
import org.fieldproof.ui.Screen
import org.fieldproof.ui.components.CardRow
import org.fieldproof.ui.components.FpSwitch
import org.fieldproof.ui.components.Helper
import org.fieldproof.ui.components.RowDivider
import org.fieldproof.ui.components.SectionLabel
import org.fieldproof.ui.theme.Fp
import org.fieldproof.ui.theme.FpType
import kotlin.math.cos
import kotlin.math.sin

// Test farmers: only a test surveyor account sees any of this. Real farmers
// never skip anything; the server refuses a test farmer from a normal account.

private val AmberText = Color(0xFF7A3E06)

@Composable
private fun AmberCard(content: @Composable () -> Unit) {
    Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(14.dp)).background(Fp.AmberLight)) { content() }
}

/** Step 1, test accounts only: the Test farmer switch. */
@Composable
fun TestFarmerSwitch(f: Farmer, onChange: (Boolean) -> Unit) {
    SectionLabel(stringResource(R.string.test_section))
    AmberCard {
        CardRow {
            Text(stringResource(R.string.test_farmer), style = FpType.Body.copy(fontSize = 17.sp, color = AmberText, fontWeight = FontWeight.SemiBold), modifier = Modifier.weight(1f))
            FpSwitch(f.isTest, onChange)
        }
    }
    Helper(stringResource(R.string.test_farmer_help))
}

/** Small TEST FARMER line under the top bar of a test farmer's steps. */
@Composable
fun TestFarmerTag(f: Farmer) {
    if (!f.isTest) return
    Box(Modifier.padding(top = 6.dp).clip(RoundedCornerShape(99.dp)).background(Fp.AmberLight).padding(horizontal = 10.dp, vertical = 3.dp)) {
        Text(stringResource(R.string.test_farmer_tag), style = FpType.Small.copy(color = Fp.Amber, fontWeight = FontWeight.Bold, fontSize = 12.sp))
    }
}

@Composable
private fun OptionRow(icon: ImageVector, text: String, onClick: () -> Unit) {
    Row(Modifier.fillMaxWidth().clickable(onClick = onClick).padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
        Box(Modifier.size(30.dp).clip(RoundedCornerShape(7.dp)).background(Color.White), contentAlignment = Alignment.Center) {
            Icon(icon, null, tint = Fp.Amber, modifier = Modifier.size(16.dp))
        }
        Spacer(Modifier.width(12.dp))
        Text(text, style = FpType.Body.copy(fontSize = 17.sp, color = AmberText, fontWeight = FontWeight.SemiBold), modifier = Modifier.weight(1f))
        Icon(Lucide.ChevronRight, null, tint = Fp.Amber, modifier = Modifier.size(18.dp))
    }
}

/** A ~1.2 acre sample field around a point: a 16-sided shape, 40 m across each way. */
fun sampleRing(center: LatLng): List<LatLng> {
    val r = 6378137.0
    return (0 until 16).map { i ->
        val a = 2 * Math.PI * i / 16
        val e = 40.0 * cos(a) * (1 + 0.08 * sin(3 * a))
        val n = 40.0 * sin(a)
        LatLng(center.lat + n / r * 180 / Math.PI, center.lng + e / (r * cos(Math.toRadians(center.lat))) * 180 / Math.PI)
    }
}

/** The first polygon in a KML file, as an open ring; null if there isn't a usable one. */
fun ringFromKml(text: String): List<LatLng>? {
    val coords = Regex("<coordinates>([\\s\\S]*?)</coordinates>", RegexOption.IGNORE_CASE).find(text)?.groupValues?.get(1) ?: return null
    val pts = coords.trim().split(Regex("\\s+")).mapNotNull { t ->
        val p = t.split(',')
        val lng = p.getOrNull(0)?.toDoubleOrNull()
        val lat = p.getOrNull(1)?.toDoubleOrNull()
        if (lat == null || lng == null || lat !in -90.0..90.0 || lng !in -180.0..180.0) null else LatLng(lat, lng)
    }.toMutableList()
    if (pts.size > 1 && pts.first() == pts.last()) pts.removeAt(pts.lastIndex)
    if (pts.size < 3 || Geo.area(pts) < 50) return null
    return pts
}

/** Step 4 for a test farmer: a sample boundary, a KML file, or no boundary. */
@Composable
fun TestBoundaryOptions(nav: Navigator, f: Farmer, landId: String?, before: () -> Unit) {
    if (!f.isTest) return
    val app = FieldproofApp.instance
    val repo = app.repo
    val scope = rememberCoroutineScope()
    val ctx = LocalContext.current
    val any by app.gps.lastAnyLocation.collectAsState()
    fun next() {
        nav.reset(Screen.Home)
        nav.push(Screen.FarmDetails(f.id))
    }
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri: Uri? ->
        if (uri == null) return@rememberLauncherForActivityResult
        val text = runCatching { ctx.contentResolver.openInputStream(uri)?.use { it.readBytes().take(5_000_000).toByteArray().decodeToString() } }.getOrNull()
        val ring = text?.let { ringFromKml(it) }
        if (ring == null) {
            Toast.makeText(ctx, ctx.getString(R.string.test_kml_bad), Toast.LENGTH_LONG).show()
            return@rememberLauncherForActivityResult
        }
        before()
        scope.launch { repo.saveTestBoundary(f.id, landId, ring); next() }
    }
    SectionLabel(stringResource(R.string.test_section))
    AmberCard {
        OptionRow(Lucide.Map, stringResource(R.string.test_sample_boundary)) {
            val here = any?.let { LatLng(it.latitude, it.longitude) }
            if (here == null) {
                Toast.makeText(ctx, ctx.getString(R.string.test_need_location), Toast.LENGTH_LONG).show()
            } else {
                before()
                scope.launch { repo.saveTestBoundary(f.id, landId, sampleRing(here)); next() }
            }
        }
        RowDivider(start = 58.dp)
        OptionRow(Lucide.FileDown, stringResource(R.string.test_upload_kml)) {
            picker.launch(arrayOf("application/vnd.google-earth.kml+xml", "application/xml", "text/xml", "text/plain", "application/octet-stream"))
        }
        RowDivider(start = 58.dp)
        OptionRow(Lucide.ChevronRight, stringResource(R.string.test_skip_boundary)) {
            before()
            scope.launch { repo.skipTestBoundary(f.id); next() }
        }
    }
    Helper(stringResource(R.string.test_only_note))
}

private val STATES = listOf(
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana",
    "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal",
    "Andaman and Nicobar Islands", "Chandigarh", "Dadra and Nagar Haveli and Daman and Diu", "Delhi",
    "Jammu and Kashmir", "Ladakh", "Lakshadweep", "Puducherry",
)

/**
 * Step 1, test farmers only: type the place instead of taking it from GPS, so a
 * test farmer can match an Aadhaar from any district (the KYC agent compares them).
 */
@Composable
fun TestPlaceOption(f: Farmer, edit: ((Farmer) -> Farmer) -> Unit) {
    if (!f.isTest) return
    var open by remember { mutableStateOf(false) }
    Spacer(Modifier.size(10.dp))
    AmberCard { OptionRow(Lucide.MapPin, stringResource(R.string.test_change_place)) { open = true } }
    if (open) TestPlaceDialog(f, onDismiss = { open = false }) { v ->
        open = false
        edit { it.copy(villageId = v.id, villageName = v.name, block = v.block, district = v.district, typedPlace = true) }
    }
}

@Composable
private fun TestPlaceDialog(f: Farmer, onDismiss: () -> Unit, onSaved: (org.fieldproof.data.Village) -> Unit) {
    val repo = FieldproofApp.instance.repo
    val scope = rememberCoroutineScope()
    var state by remember { mutableStateOf("") }
    var district by remember { mutableStateOf(if (f.typedPlace) f.district else "") }
    var block by remember { mutableStateOf(if (f.typedPlace) f.block else "") }
    var village by remember { mutableStateOf(if (f.typedPlace) f.villageName else "") }
    var stateOpen by remember { mutableStateOf(false) }
    var saving by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val failed = stringResource(R.string.test_place_failed)
    val ok = state.isNotEmpty() && listOf(district, block, village).all { it.trim().length >= 2 }

    @Composable
    fun Field(value: String, onChange: (String) -> Unit, hint: String) {
        Box(Modifier.fillMaxWidth().padding(top = 8.dp).clip(RoundedCornerShape(10.dp)).background(Fp.Bg).padding(14.dp)) {
            FpTextField(value, onChange, hint, Modifier.fillMaxWidth())
        }
    }
    AlertDialog(
        onDismissRequest = { if (!saving) onDismiss() },
        title = { Text(stringResource(R.string.test_place_title), style = FpType.Headline) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Helper(stringResource(R.string.test_place_help))
                Box {
                    Row(
                        Modifier.fillMaxWidth().padding(top = 8.dp).clip(RoundedCornerShape(10.dp)).background(Fp.Bg)
                            .clickable { stateOpen = true }.padding(14.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text(
                            state.ifEmpty { stringResource(R.string.test_state) },
                            style = FpType.Body.copy(fontSize = 17.sp, color = if (state.isEmpty()) Fp.Text3 else Fp.Text),
                            modifier = Modifier.weight(1f),
                        )
                        Icon(Lucide.ChevronDown, null, tint = Fp.Text2, modifier = Modifier.size(18.dp))
                    }
                    DropdownMenu(stateOpen, { stateOpen = false }, containerColor = Color.White, modifier = Modifier.heightIn(max = 360.dp)) {
                        STATES.forEach { st ->
                            DropdownMenuItem(
                                text = { Text(st, style = FpType.Body.copy(fontWeight = if (st == state) FontWeight.SemiBold else FontWeight.Normal)) },
                                onClick = { state = st; stateOpen = false },
                            )
                        }
                    }
                }
                Field(district, { district = it }, stringResource(R.string.district))
                Field(block, { block = it }, stringResource(R.string.block))
                Field(village, { village = it }, stringResource(R.string.village_row))
                error?.let { Helper(it, color = Fp.Red) }
            }
        },
        confirmButton = {
            TextButton(enabled = ok && !saving, onClick = {
                saving = true
                error = null
                scope.launch {
                    try {
                        onSaved(repo.testVillage(state, district.trim(), block.trim(), village.trim()))
                    } catch (e: Exception) {
                        error = failed
                    }
                    saving = false
                }
            }) { Text(stringResource(R.string.save), color = if (ok && !saving) Fp.Green else Fp.Text3) }
        },
        dismissButton = { TextButton(onClick = onDismiss, enabled = !saving) { Text(stringResource(R.string.cancel), color = Fp.Text2) } },
        containerColor = Color.White,
    )
}

/**
 * Aadhaar step, test farmers only: take the front and back from the gallery
 * (e.g. a saved e-Aadhaar), to try the KYC agent without the card in hand.
 * Same processing as a camera photo, without the location stamp.
 */
@Composable
fun TestAadhaarGallery(f: Farmer, onPhoto: (org.fieldproof.data.Photo) -> Unit) {
    if (!f.isTest) return
    val app = FieldproofApp.instance
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    var kind by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.PickVisualMedia()) { uri: Uri? ->
        val k = kind
        kind = null
        if (uri == null || k == null) return@rememberLauncherForActivityResult
        busy = true
        scope.launch {
            val photo = runCatching {
                withContext(Dispatchers.IO) {
                    val raw = File(ctx.cacheDir, "raw-${System.currentTimeMillis()}.img")
                    ctx.contentResolver.openInputStream(uri)!!.use { input -> raw.outputStream().use { input.copyTo(it) } }
                    val id = org.fieldproof.data.newId()
                    val p = PhotoProcessing.process(raw, File(app.repo.photoDir, "$id.jpg"), null, stamp = false)
                    // Test only: no sharpness gate, the agent says if it can't read it.
                    org.fieldproof.data.Photo(id, k, p.file.absolutePath, "image/jpeg", null, null, null, null, p.capturedAt, p.sharpness, readable = true)
                }
            }.getOrNull()
            busy = false
            if (photo == null) Toast.makeText(ctx, ctx.getString(R.string.test_gallery_failed), Toast.LENGTH_LONG).show() else onPhoto(photo)
        }
    }
    fun pick(k: String) {
        if (busy) return
        kind = k
        picker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly))
    }
    SectionLabel(stringResource(R.string.test_section))
    AmberCard {
        OptionRow(Lucide.Image, stringResource(R.string.test_gallery_front)) { pick("aadhaar_front") }
        RowDivider(start = 58.dp)
        OptionRow(Lucide.Image, stringResource(R.string.test_gallery_back)) { pick("aadhaar_back") }
    }
    Helper(stringResource(if (busy) R.string.test_gallery_busy else R.string.test_gallery_note))
}
