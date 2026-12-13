param([switch]$Check)

$ErrorActionPreference = 'SilentlyContinue'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $OutputEncoding

$ROOT = $PSScriptRoot
$ADB_PATH = Join-Path $ROOT 'adb\adb.exe'
$UI_PATH = Join-Path $ROOT 'ui.html'
$APK_CACHE_DIR = Join-Path $ROOT 'apk_cache'
$APK_URL = 'https://roman-try.pages.dev/api/apk/download'
$PACKAGE = 'com.thaifleet.driver'
$PERM = 'android.permission.WRITE_SECURE_SETTINGS'
$MIN_VC = 16

function Invoke-Adb {
    param([string[]]$ArgList, [string]$Serial = '', [int]$TimeoutSec = 15)
    if (-not (Test-Path $ADB_PATH)) {
        return @{ ok=$false; rc=-1; cmd='adb'; stdout=''; stderr='adb.exe not found in portable folder'; error_code='ERR-USB-001' }
    }
    $fullArgs = @()
    if ($Serial) { $fullArgs += @('-s', $Serial) }
    $fullArgs += $ArgList

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $ADB_PATH
    $psi.Arguments = ($fullArgs | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    try {
        $p = [System.Diagnostics.Process]::Start($psi)
        $outTask = $p.StandardOutput.ReadToEndAsync()
        $errTask = $p.StandardError.ReadToEndAsync()
        if (-not $p.WaitForExit($TimeoutSec * 1000)) {
            try { $p.Kill() } catch {}
            return @{ ok=$false; rc=-2; cmd=("adb " + $psi.Arguments); stdout=''; stderr="Timed out after ${TimeoutSec}s"; error_code='ERR-USB-010' }
        }
        $stdout = ($outTask.Result).Trim()
        $stderr = ($errTask.Result).Trim()
        return @{ ok=($p.ExitCode -eq 0); rc=$p.ExitCode; cmd=("adb " + $psi.Arguments); stdout=$stdout; stderr=$stderr; error_code='' }
    } catch {
        return @{ ok=$false; rc=-3; cmd=("adb " + $psi.Arguments); stdout=''; stderr=$_.Exception.Message; error_code='ERR-USB-010' }
    }
}

function New-ErrObj {
    param([string]$Code, [string]$Title, [string]$Where, [string]$Cause, [string[]]$Steps, [string]$Cmd='', [string]$Out='', [string]$Err='')
    return @{
        ok = $false
        error_code = $Code
        title = $Title
        where = $Where
        cause = $Cause
        steps = @($Steps)
        raw = @{ cmd=$Cmd; stdout=$Out; stderr=$Err }
    }
}

function Get-BrandSteps([string]$Manuf) {
    $m = ($Manuf + '').ToLower()
    if ($m -match 'oppo|realme|oneplus') {
        return @(
            "บนมือถือ OPPO / Realme / OnePlus: กดปุ่ม '⚙️ เปิดหน้าตัวเลือกนักพัฒนาบนมือถือ' (หรือ การตั้งค่า → ตั้งค่าระบบ → ตัวเลือกสำหรับนักพัฒนา)",
            "เลื่อนลงไปเกือบล่างสุด หาเมนู 'ปิดการตรวจสอบสิทธิ์' (Disable Permission Monitoring) แล้วเปิดเป็น ON",
            "กลับมาที่โปรแกรมนี้แล้วกดปุ่ม '🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS' อีกครั้งครับ"
        )
    }
    if ($m -match 'xiaomi|redmi|poco') {
        return @(
            "บนมือถือ Xiaomi / Redmi / POCO: เข้า การตั้งค่า → การตั้งค่าเพิ่มเติม → ตัวเลือกสำหรับนักพัฒนา",
            "เปิดสวิตช์ 'การแก้ไขข้อบกพร่อง USB (การตั้งค่าความปลอดภัย)' และ 'ติดตั้งผ่าน USB'",
            "กลับมาที่โปรแกรมนี้แล้วกดปุ่ม '🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS' อีกครั้งครับ"
        )
    }
    if ($m -match 'vivo|iqoo') {
        return @(
            "บนมือถือ vivo / iQOO: เข้า การตั้งค่า → ระบบ → ตัวเลือกสำหรับนักพัฒนา",
            "เปิด 'การแก้ไขข้อบกพร่อง USB' และหากมีเมนู 'USB Debugging (Security Settings)' หรือ 'ปิดการตรวจสอบสิทธิ์' ให้เปิดด้วย",
            "กลับมาที่โปรแกรมนี้แล้วกดปุ่ม '🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS' อีกครั้งครับ"
        )
    }
    return @(
        "บนมือถือ: เข้า การตั้งค่า → ตัวเลือกสำหรับนักพัฒนา (Developer Options)",
        "ตรวจสอบว่าเปิด 'การแก้ไขข้อบกพร่อง USB (USB Debugging)' และ 'ปิดการตรวจสอบสิทธิ์ (Disable Permission Monitoring)' (ถ้ามี)",
        "กดปุ่ม '🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS' อีกครั้งครับ"
    )
}

function Inspect-Device([string]$Serial) {
    $manuf = (Invoke-Adb @('shell','getprop','ro.product.manufacturer') $Serial 6).stdout
    if (-not $manuf) { $manuf = 'Android' }
    $model = (Invoke-Adb @('shell','getprop','ro.product.model') $Serial 6).stdout
    if (-not $model) { $model = $Serial }
    $aver = (Invoke-Adb @('shell','getprop','ro.build.version.release') $Serial 6).stdout
    $sdk = (Invoke-Adb @('shell','getprop','ro.build.version.sdk') $Serial 6).stdout

    $bat = $null
    $rb = Invoke-Adb @('shell','dumpsys','battery') $Serial 6
    if ($rb.ok -and $rb.stdout -match 'level:\s*(\d+)') { $bat = [int]$Matches[1] }

    $rl = Invoke-Adb @('shell','settings','get','secure','location_mode') $Serial 6
    $locRaw = $rl.stdout
    $gpsOn = ($locRaw -eq '1' -or $locRaw -eq '2' -or $locRaw -eq '3')

    $rp = Invoke-Adb @('shell','dumpsys','package',$PACKAGE) $Serial 8
    $installed = $false; $vname = ''; $vcode = 0; $decl = $false; $granted = $false
    if ($rp.ok -and $rp.stdout.Contains("Package [$PACKAGE]")) {
        $installed = $true
        if ($rp.stdout -match 'versionCode=(\d+)') { $vcode = [int]$Matches[1] }
        if ($rp.stdout -match 'versionName=([^\s]+)') { $vname = $Matches[1] }
        if ($rp.stdout.Contains($PERM)) { $decl = $true }
        if ($rp.stdout -match ([regex]::Escape($PERM) + ':\s*granted=true')) { $granted = $true }
    }

    return @{
        serial = $Serial
        state = 'device'
        manufacturer = $manuf
        model = $model
        android_ver = $aver
        sdk_int = $sdk
        battery_pct = $bat
        gps_on = $gpsOn
        location_mode_raw = $locRaw
        app_installed = $installed
        app_version_name = $vname
        app_version_code = $vcode
        perm_declared = $decl
        perm_granted = $granted
    }
}

function Get-ScanStatus {
    if (-not (Test-Path $ADB_PATH)) {
        return @{
            adb_ready = $false; devices = @()
            diagnosis = New-ErrObj 'ERR-USB-001' 'ไม่พบไฟล์ adb.exe ในโฟลเดอร์โปรแกรม' 'ขั้นเตรียมระบบ' 'กรุณาแตกไฟล์ ZIP ทั้งหมดออกมาก่อนเปิดใช้งาน (อย่ารันจากข้างใน ZIP โดยตรง)' @('คลิกขวาไฟล์ ZIP → Extract All (แตกไฟล์ทั้งหมด) ลงโฟลเดอร์ใหม่ แล้วค่อยดับเบิลคลิกไฟล์ .bat ครับ')
        }
    }
    $r = Invoke-Adb @('devices','-l') '' 8
    if (-not $r.ok) {
        return @{
            adb_ready = $false; devices = @()
            diagnosis = New-ErrObj 'ERR-USB-010' 'ไม่สามารถรัน ADB ได้' 'ขั้นสแกน USB' $r.stderr @('ลองกดปุ่ม รีเซ็ต ADB ด้านบน') $r.cmd $r.stdout $r.stderr
        }
    }
    $devs = @()
    $lines = $r.stdout -split "`r?`n"
    for ($i = 1; $i -lt $lines.Count; $i++) {
        $ln = $lines[$i].Trim()
        if (-not $ln) { continue }
        $parts = $ln -split '\s+'
        if ($parts.Count -lt 2) { continue }
        $ser = $parts[0]; $st = $parts[1]
        if ($st -eq 'device') {
            $devs += (Inspect-Device $ser)
        } else {
            $devs += @{ serial=$ser; state=$st; manufacturer=''; model=$ser; android_ver=''; sdk_int=''; battery_pct=$null; gps_on=$false; location_mode_raw=''; app_installed=$false; app_version_name=''; app_version_code=0; perm_declared=$false; perm_granted=$false }
        }
    }

    $diag = $null
    if ($devs.Count -eq 0) {
        $diag = New-ErrObj 'ERR-USB-002' 'ยังไม่พบมือถือ Android เชื่อมต่อผ่านสาย USB' 'ขั้นตอนที่ 1: เชื่อมต่อสาย USB' 'ยังไม่ได้เสียบสาย USB, สายชาร์จไม่มี Data, หรือยังไม่ได้เปิด USB Debugging' @(
            "เสียบสาย USB ชนิดรับส่งข้อมูล (Data Cable) ระหว่างมือถือ Android กับคอมพิวเตอร์เครื่องนี้",
            "บนมือถือ: เข้า การตั้งค่า → เกี่ยวกับโทรศัพท์ → แตะ 'หมายเลขบิลด์ (Build Number)' 7 ครั้ง",
            "เข้า 'ตัวเลือกสำหรับนักพัฒนา (Developer Options)' → เปิด 'การแก้ไขข้อบกพร่อง USB (USB Debugging)'",
            "เลือกโหมด USB เป็น 'ถ่ายโอนไฟล์ (File Transfer / MTP)'"
        ) $r.cmd $r.stdout $r.stderr
    } else {
        $f = $devs[0]
        if ($f.state -eq 'unauthorized') {
            $diag = New-ErrObj 'ERR-USB-003' "มือถือเชื่อมต่อแล้ว แต่ยังไม่ได้กด 'อนุญาต (Allow)' บนหน้าจอมือถือ" 'ขั้นตอนที่ 1: ยืนยันสิทธิ์ USB' 'สถานะ unauthorized — รอเจ้าของเครื่องกดยืนยันบนหน้าจอมือถือ' @(
                "ปลดล็อกหน้าจอมือถือตอนนี้",
                "ติ๊ก 'อนุญาตเสมอจากคอมพิวเตอร์เครื่องนี้' แล้วกด 'อนุญาต (Allow)'",
                "ถ้าไม่เด้ง ให้ถอดสาย USB แล้วเสียบใหม่ครับ"
            ) $r.cmd $r.stdout $r.stderr
        } elseif ($f.state -eq 'offline') {
            $diag = New-ErrObj 'ERR-USB-004' 'การเชื่อมต่อ USB หลุด/ค้าง (offline)' 'ขั้นตอนที่ 1: สถานะสาย USB' 'สายหลวมหรือพอร์ต USB ขาดการเชื่อมต่อ' @("กดปุ่ม '🔄 รีเซ็ต ADB' หรือถอดเสียบสายใหม่") $r.cmd $r.stdout $r.stderr
        } elseif (-not $f.app_installed) {
            $diag = New-ErrObj 'ERR-USB-005' 'ยังไม่พบแอป ThaiFleet Driver ในมือถือเครื่องนี้' 'ขั้นตอนที่ 2: ตรวจสอบแอป' "ไม่พบแพ็กเกจ $PACKAGE บนเครื่อง $($f.manufacturer) $($f.model)" @("กดปุ่ม '📦 1. โหลดและติดตั้งแอป ThaiFleet ล่าสุดผ่าน USB' เพื่อติดตั้งอัตโนมัติทันที!")
        } elseif ($f.app_version_code -lt $MIN_VC -or -not $f.perm_declared) {
            $diag = New-ErrObj 'ERR-USB-006' "แอปในมือถือเป็นเวอร์ชันเก่า (v$($f.app_version_name)) ยังไม่รองรับปลดล็อก GPS" 'ขั้นตอนที่ 2: เวอร์ชันแอป' "ต้องเป็นเวอร์ชัน v2.7.0 ขึ้นไป (code >= 16)" @("กดปุ่ม '📦 1. โหลดและติดตั้งแอป ThaiFleet ล่าสุดผ่าน USB' เพื่ออัปเดตทับทันที (ข้อมูลไม่หาย)")
        }
    }
    return @{ adb_ready=$true; devices=@($devs); diagnosis=$diag }
}

function Action-Install([string]$Serial) {
    if (-not $Serial) { return New-ErrObj 'ERR-USB-002' 'ยังไม่พบมือถือเชื่อมต่อ' 'ขั้นตอนที่ 2' 'ไม่ได้เลือกอุปกรณ์ USB' @('เสียบสาย USB และเปิด USB Debugging ก่อนครับ') }
    if (-not (Test-Path $APK_CACHE_DIR)) { New-Item -ItemType Directory -Path $APK_CACHE_DIR -Force | Out-Null }
    $apkFile = Join-Path $APK_CACHE_DIR 'ThaiFleet-latest.apk'
    # Always try downloading latest APK if missing or older than 12 hours
    $needDownload = (-not (Test-Path $apkFile)) -or ((Get-Item $apkFile).Length -lt 1000000) -or (((Get-Date) - (Get-Item $apkFile).LastWriteTime).TotalHours -gt 12)
    if ($needDownload) {
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -Uri $APK_URL -OutFile $apkFile -UseBasicParsing -TimeoutSec 90
        } catch {
            if (-not (Test-Path $apkFile)) {
                return New-ErrObj 'ERR-USB-008' 'ดาวน์โหลดไฟล์ APK จากเซิร์ฟเวอร์ไม่สำเร็จ' 'ขั้นตอนที่ 2: โหลดไฟล์ APK' $_.Exception.Message @(
                    "ตรวจสอบว่าคอมพิวเตอร์เครื่องนี้เชื่อมต่ออินเทอร์เน็ตแล้ว",
                    "หรือเปิด https://roman-try.pages.dev/download บนมือถือเพื่อโหลดและติดตั้งแอปด้วยตัวเองก่อน"
                ) $APK_URL '' $_.Exception.Message
            }
        }
    }
    $r = Invoke-Adb @('install','-r','-g',$apkFile) $Serial 60
    $comb = ($r.stdout + "`n" + $r.stderr).Trim()
    if ($r.ok -and $comb -match 'Success') {
        return @{ ok=$true; message='✅ ติดตั้ง / อัปเดตแอป ThaiFleet เวอร์ชันล่าสุดผ่านสาย USB สำเร็จแล้ว!'; raw=@{ cmd=$r.cmd; stdout=$r.stdout; stderr=$r.stderr } }
    }
    $steps = @("ดูหน้าจอมือถือว่ามีป๊อปอัปถามอนุญาต 'ติดตั้งผ่าน USB (Install via USB)' หรือไม่ แล้วกดอนุญาต")
    if ($comb -match 'INSTALL_FAILED_USER_RESTRICTED') {
        $steps = @("บนมือถือ: เข้า ตัวเลือกสำหรับนักพัฒนา → เปิด 'ติดตั้งผ่าน USB (Install via USB)'", "หรือเปิด https://roman-try.pages.dev/download บนมือถือเพื่อโหลดติดตั้งตรง")
    } elseif ($comb -match 'INSTALL_FAILED_UPDATE_INCOMPATIBLE') {
        $steps = @("ถอนการติดตั้งแอป ThaiFleet ตัวเก่าบนมือถือออกก่อน แล้วกดติดตั้งใหม่ครับ")
    }
    return New-ErrObj 'ERR-USB-008' 'ติดตั้งแอปผ่านสาย USB ไม่สำเร็จ' 'ขั้นตอนที่ 2: adb install' $comb $steps $r.cmd $r.stdout $r.stderr
}

function Action-Grant([string]$Serial) {
    if (-not $Serial) { return New-ErrObj 'ERR-USB-002' 'ยังไม่พบมือถือเชื่อมต่อ' 'ขั้นตอนที่ 3' 'ไม่ได้เลือกอุปกรณ์ USB' @('เสียบสาย USB และเปิด USB Debugging ก่อนครับ') }
    $info = Inspect-Device $Serial
    if (-not $info.app_installed) {
        return New-ErrObj 'ERR-USB-005' 'ยังไม่ได้ติดตั้งแอป ThaiFleet บนมือถือ' 'ขั้นตอนที่ 3: มอบสิทธิ์' "ไม่พบแพ็กเกจ $PACKAGE" @("กดปุ่ม '📦 1. โหลดและติดตั้งแอป ThaiFleet ล่าสุดผ่าน USB' ก่อนครับ")
    }
    if ($info.app_version_code -lt $MIN_VC -or -not $info.perm_declared) {
        return New-ErrObj 'ERR-USB-006' "แอปในมือถือเป็นเวอร์ชันเก่า (v$($info.app_version_name))" 'ขั้นตอนที่ 3: มอบสิทธิ์' 'แอปเก่ากว่า v2.7.0 ยังไม่ได้ขอสิทธิ์ WRITE_SECURE_SETTINGS' @("กดปุ่ม '📦 1. โหลดและติดตั้งแอป ThaiFleet ล่าสุดผ่าน USB' ก่อนครับ")
    }
    $r = Invoke-Adb @('shell','pm','grant',$PACKAGE,$PERM) $Serial 12
    $after = Inspect-Device $Serial
    if ($r.ok -and $after.perm_granted) {
        return @{ ok=$true; message="🔓 ปลดล็อกสิทธิ์ WRITE_SECURE_SETTINGS บน $($info.manufacturer) $($info.model) สำเร็จ 100%!"; raw=@{ cmd=$r.cmd; stdout=if($r.stdout){$r.stdout}else{'(OK)'}; stderr=$r.stderr } }
    }
    $comb = ($r.stdout + "`n" + $r.stderr).Trim()
    if ($comb -match 'SecurityException|GRANT_RUNTIME_PERMISSIONS|Operation not allowed') {
        return New-ErrObj 'ERR-USB-007' "มือถือ $($info.manufacturer) บล็อกคำสั่งปลดล็อกสิทธิ์ (ต้องเปิดสวิตช์ความปลอดภัย 1 จุด)" 'ขั้นตอนที่ 3: adb shell pm grant' "ระบบของ $($info.manufacturer) ($($info.model), Android $($info.android_ver)) ล็อกการมอบสิทธิ์ผ่าน USB ไว้ชั่วคราว" (Get-BrandSteps $info.manufacturer) $r.cmd $r.stdout $r.stderr
    }
    return New-ErrObj 'ERR-USB-010' 'มอบสิทธิ์ WRITE_SECURE_SETTINGS ไม่สำเร็จ' 'ขั้นตอนที่ 3: pm grant' $comb (Get-BrandSteps $info.manufacturer) $r.cmd $r.stdout $r.stderr
}

function Action-TestForceGps([string]$Serial) {
    if (-not $Serial) { return New-ErrObj 'ERR-USB-002' 'ยังไม่พบมือถือเชื่อมต่อ' 'ขั้นตอนที่ 4' 'ไม่ได้เลือกอุปกรณ์ USB' @('เสียบสาย USB และเปิด USB Debugging ก่อนครับ') }
    $info = Inspect-Device $Serial
    if (-not $info.perm_granted) {
        return New-ErrObj 'ERR-USB-007' 'ยังไม่ได้ปลดล็อกสิทธิ์ WRITE_SECURE_SETTINGS' 'ขั้นตอนที่ 4: ทดสอบบังคับเปิด GPS' 'ต้องกดปลดล็อกในขั้นที่ 2 ให้ผ่านก่อน' @("กดปุ่ม '🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS' ก่อนแล้วค่อยทดสอบครับ")
    }
    $logs = @()
    $rOff = Invoke-Adb @('shell','settings','put','secure','location_mode','0') $Serial 8
    $logs += "[1] ปิด GPS จำลอง: rc=$($rOff.rc) $($rOff.stderr)"
    Start-Sleep -Milliseconds 1000
    $mid = Inspect-Device $Serial
    $logs += "[2] สถานะหลังปิด: location_mode=$($mid.location_mode_raw) (gps_on=$($mid.gps_on))"
    $rTrig = Invoke-Adb @('shell','am','start','-n',"$PACKAGE/.MainActivity",'--ez','force_gps_on','true','--ez','test_mode','true') $Serial 10
    $logs += "[3] สั่งแอปบังคับเปิด GPS: rc=$($rTrig.rc) $($rTrig.stdout) $($rTrig.stderr)"
    Start-Sleep -Milliseconds 2200
    $after = Inspect-Device $Serial
    $logs += "[4] สถานะหลังแอปสั่งเปิด: location_mode=$($after.location_mode_raw) (gps_on=$($after.gps_on))"
    if ($after.gps_on) {
        return @{ ok=$true; message="🎉 ทดสอบผ่าน 100%! แอป ThaiFleet บังคับเปิด GPS กลับมาเป็น ON (mode $($after.location_mode_raw)) บน $($info.manufacturer) $($info.model) ได้เองอัตโนมัติ!"; raw=@{ cmd=$rTrig.cmd; stdout=($logs -join "`n"); stderr='' } }
    }
    Invoke-Adb @('shell','settings','put','secure','location_mode','3') $Serial 6 | Out-Null
    return New-ErrObj 'ERR-USB-009' "ปลดล็อกสิทธิ์ผ่านแล้ว แต่ ROM ของ $($info.manufacturer) (Android $($info.android_ver)) บล็อกการเปลี่ยนสวิตช์ GPS จากแอป" 'ขั้นตอนที่ 4: ทดสอบบังคับเปิด GPS' 'Android 14–16 ของบางยี่ห้อจำกัดให้เฉพาะระบบ/MDM สลับ location_mode ได้ (โปรแกรมเปิด GPS กลับคืนให้มือถือแล้ว)' @(
        "เมื่อกดปุ่ม '🛰️ บังคับเปิด GPS' จากหน้าแอดมิน แอปจะสลับใช้โหมดสำรองให้อัตโนมัติ: ส่งเสียงเตือนฉุกเฉิน + สั่น + เด้งหน้าสวิตช์ GPS ให้คนขับกดเปิดใน 1 แตะ",
        "หากต้องการสลับเปิด GPS เงียบๆ 100% บน Android 15–16 ทุกยี่ห้อ จะต้องตั้งค่าเครื่องบริษัทแบบ Android Enterprise Device Owner (MDM)"
    ) $rTrig.cmd ($logs -join "`n") $rTrig.stderr
}

if ($Check) {
    (Get-ScanStatus | ConvertTo-Json -Depth 6)
    exit 0
}

# Pick free port dynamically
$tcp = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, 0)
$tcp.Start()
$port = $tcp.LocalEndpoint.Port
$tcp.Stop()

$listener = New-Object System.Net.HttpListener
$prefix = "http://127.0.0.1:$port/"
$listener.Prefixes.Add($prefix)
$listener.Start()

# Launch frameless desktop app window via Edge/Chrome
$browsers = @(
    'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    'C:\Program Files\Google\Chrome\Application\chrome.exe',
    'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe'
)
$opened = $false
foreach ($b in $browsers) {
    if (Test-Path $b) {
        Start-Process -FilePath $b -ArgumentList "--app=$prefix", "--window-size=980,820"
        $opened = $true
        break
    }
}
if (-not $opened) { Start-Process $prefix }

function Send-Bytes($resp, [byte[]]$bytes, [string]$ctype, [int]$code=200) {
    $resp.StatusCode = $code
    $resp.ContentType = $ctype
    $resp.Headers.Add('Cache-Control', 'no-store')
    $resp.ContentLength64 = $bytes.Length
    $resp.OutputStream.Write($bytes, 0, $bytes.Length)
    $resp.OutputStream.Close()
}

$running = $true
while ($running -and $listener.IsListening) {
    try {
        # Auto-exit cleanly after 60s of inactivity (e.g., after user closes the GUI window)
        $ctxTask = $listener.GetContextAsync()
        if (-not $ctxTask.Wait(60000)) {
            break
        }
        $ctx = $ctxTask.Result
        $req = $ctx.Request
        $resp = $ctx.Response
        $path = $req.Url.AbsolutePath

        if ($req.HttpMethod -eq 'GET' -and ($path -eq '/' -or $path -eq '/index.html')) {
            $htmlBytes = [System.IO.File]::ReadAllBytes($UI_PATH)
            Send-Bytes $resp $htmlBytes 'text/html; charset=utf-8'
        } elseif ($req.HttpMethod -eq 'GET' -and $path -eq '/api/status') {
            $json = (Get-ScanStatus | ConvertTo-Json -Depth 6 -Compress)
            Send-Bytes $resp ([System.Text.Encoding]::UTF8.GetBytes($json)) 'application/json; charset=utf-8'
        } elseif ($req.HttpMethod -eq 'POST') {
            $sr = New-Object System.IO.StreamReader($req.InputStream, [System.Text.Encoding]::UTF8)
            $bodyStr = $sr.ReadToEnd()
            $serial = ''
            try { $bodyObj = $bodyStr | ConvertFrom-Json; if ($bodyObj.serial) { $serial = [string]$bodyObj.serial } } catch {}

            if ($path -eq '/api/shutdown') {
                Send-Bytes $resp ([System.Text.Encoding]::UTF8.GetBytes('{"ok":true}')) 'application/json; charset=utf-8'
                $running = $false
                break
            } elseif ($path -eq '/api/install') {
                $res = Action-Install $serial
            } elseif ($path -eq '/api/grant') {
                $res = Action-Grant $serial
            } elseif ($path -eq '/api/test-force-gps') {
                $res = Action-TestForceGps $serial
            } elseif ($path -eq '/api/open-dev') {
                $rDev = Invoke-Adb @('shell','am','start','-a','android.settings.APPLICATION_DEVELOPMENT_SETTINGS') $serial 8
                $res = if ($rDev.ok) { @{ ok=$true; message="⚙️ เปิดหน้า 'ตัวเลือกสำหรับนักพัฒนา' บนหน้าจอมือถือให้แล้วครับ!" } } else { New-ErrObj 'ERR-USB-010' 'เปิดหน้าตัวเลือกนักพัฒนาไม่สำเร็จ' 'am start' $rDev.stderr @('เปิดการตั้งค่าบนมือถือด้วยตัวเองครับ') $rDev.cmd $rDev.stdout $rDev.stderr }
            } elseif ($path -eq '/api/reset-adb') {
                Invoke-Adb @('kill-server') '' 8 | Out-Null
                Start-Sleep -Milliseconds 500
                $rSt = Invoke-Adb @('start-server') '' 10
                $res = @{ ok=$rSt.ok; message=if($rSt.ok){'🔄 รีเซ็ต ADB Server เรียบร้อยแล้ว'}else{'❌ รีเซ็ต ADB ไม่สำเร็จ'}; raw=@{ cmd=$rSt.cmd; stdout=$rSt.stdout; stderr=$rSt.stderr } }
            } else {
                Send-Bytes $resp ([System.Text.Encoding]::UTF8.GetBytes('{"error":"not found"}')) 'application/json' 404
                continue
            }
            $json = ($res | ConvertTo-Json -Depth 6 -Compress)
            Send-Bytes $resp ([System.Text.Encoding]::UTF8.GetBytes($json)) 'application/json; charset=utf-8'
        } else {
            Send-Bytes $resp ([System.Text.Encoding]::UTF8.GetBytes('Not Found')) 'text/plain' 404
        }
    } catch {
        break
    }
}
try { $listener.Stop(); $listener.Close() } catch {}
