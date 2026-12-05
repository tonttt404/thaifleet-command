import glob
import os
import shutil
import subprocess

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
ANDROID_PROJ = os.path.join(PROJECT_ROOT, "android_driver_app")
SDK_ROOT = r"C:\Users\PC\.gemini\antigravity\scratch\android_sdk"
GRADLE_BAT = r"C:\Users\PC\.gemini\antigravity\scratch\gradle_home\gradle-8.7\bin\gradle.bat"
SRC_TESSDATA = r"C:\Users\PC\.gemini\antigravity\scratch\thai_ocr_studio\android_app\app\src\main\assets\tessdata"
SRC_ICON = r"C:\Users\PC\.gemini\antigravity\scratch\thai_ocr_studio\android_app\app\src\main\res\mipmap-xxhdpi\ic_launcher.png"
DIST_APK = os.path.join(PROJECT_ROOT, "dist", "ThaiFleet-v2.6.0-android.apk")

# Copy Thai + English OCR traineddata into APK assets
dst_tess = os.path.join(ANDROID_PROJ, "app", "src", "main", "assets", "tessdata")
os.makedirs(dst_tess, exist_ok=True)
for fname in ("tha.traineddata", "eng.traineddata"):
    src = os.path.join(SRC_TESSDATA, fname)
    dst = os.path.join(dst_tess, fname)
    if os.path.exists(src) and not os.path.exists(dst):
        shutil.copy2(src, dst)
        print(f"Copied OCR model: {fname}", flush=True)

# Copy fallback legacy mipmap icon for Android 7 compatibility
dst_icon_dir = os.path.join(ANDROID_PROJ, "app", "src", "main", "res", "mipmap-xxhdpi")
os.makedirs(dst_icon_dir, exist_ok=True)
if os.path.exists(SRC_ICON) and not os.path.exists(os.path.join(dst_icon_dir, "ic_launcher.png")):
    shutil.copy2(SRC_ICON, os.path.join(dst_icon_dir, "ic_launcher.png"))

# Locate JDK 17
jdk_candidates = (
    glob.glob(r"C:\Program Files\Microsoft\jdk-17*")
    + glob.glob(r"C:\Program Files\Eclipse Adoptium\jdk-17*")
    + glob.glob(r"C:\Program Files\Java\jdk-17*")
)
if not jdk_candidates:
    raise RuntimeError("JDK 17 not found")
java_home = sorted(jdk_candidates)[-1]
print(f"Using JAVA_HOME: {java_home}", flush=True)

with open(os.path.join(ANDROID_PROJ, "local.properties"), "w", encoding="utf-8") as f:
    f.write("sdk.dir=" + SDK_ROOT.replace("\\", "\\\\") + "\n")

env = os.environ.copy()
env["JAVA_HOME"] = java_home
env["ANDROID_HOME"] = SDK_ROOT
env["ANDROID_SDK_ROOT"] = SDK_ROOT
env["PATH"] = os.path.join(java_home, "bin") + os.pathsep + env.get("PATH", "")

print("Building ThaiFleet Driver APK (assembleRelease)...", flush=True)
subprocess.run(
    [GRADLE_BAT, "assembleRelease", "--no-daemon", "--console=plain"],
    cwd=ANDROID_PROJ,
    env=env,
    check=True,
)

built_apk = os.path.join(ANDROID_PROJ, "app", "build", "outputs", "apk", "release", "app-release.apk")
if not os.path.exists(built_apk):
    raise RuntimeError(f"Built APK not found at {built_apk}")

os.makedirs(os.path.dirname(DIST_APK), exist_ok=True)
shutil.copy2(built_apk, DIST_APK)
size_mb = os.path.getsize(DIST_APK) / (1024 * 1024)
print(f"SUCCESS: Built {DIST_APK} ({size_mb:.2f} MB)", flush=True)

apksigner = os.path.join(SDK_ROOT, "build-tools", "34.0.0", "apksigner.bat")
if os.path.exists(apksigner):
    r = subprocess.run([apksigner, "verify", "--print-certs", DIST_APK], env=env, capture_output=True, text=True)
    print("APKSIGNER RC:", r.returncode, flush=True)
    if r.stdout.strip():
        print(r.stdout.strip(), flush=True)
    if r.stderr.strip():
        print(r.stderr.strip(), flush=True)
