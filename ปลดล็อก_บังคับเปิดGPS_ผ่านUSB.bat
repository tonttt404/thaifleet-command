@echo off
chcp 65001 >nul
echo ====================================================================
echo   ThaiFleet Driver v2.7.0 — ปลดล็อกสิทธิ์บังคับเปิด GPS อัตโนมัติ (1 ครั้ง)
echo ====================================================================
echo.
echo วิธีใช้:
echo   1. เสียบสาย USB มือถือ Android (ที่ลงแอป ThaiFleet v2.7.0 แล้ว) เข้าคอมเครื่องนี้
echo   2. เปิด "การแก้ไขข้อบกพร่อง USB (USB Debugging)" ในตัวเลือกนักพัฒนาของมือถือ
echo   3. กด "อนุญาต (Allow)" บนหน้าจอมือถือหากมีป๊อปอัปถาม
echo.
set ADB=C:\Users\PC\.gemini\antigravity\scratch\android_sdk\platform-tools\adb.exe
"%ADB%" devices -l
echo.
echo กำลังมอบสิทธิ์ WRITE_SECURE_SETTINGS ให้ com.thaifleet.driver ...
"%ADB%" shell pm grant com.thaifleet.driver android.permission.WRITE_SECURE_SETTINGS
if %errorlevel%==0 (
    echo.
    echo [สำเร็จ 100%%] ปลดล็อกสิทธิ์บังคับเปิด GPS อัตโนมัติเรียบร้อยแล้ว!
    echo ตอนนี้ถอดสาย USB ออกได้ทันที และลองปิด GPS บนมือถือ แล้วกด "บังคับเปิด GPS" จากหน้าแอดมินได้เลย!
) else (
    echo.
    echo [ไม่สำเร็จ] กรุณาตรวจสอบว่า:
    echo   - เสียบสาย USB แน่นและเปิด USB Debugging แล้ว
    echo   - ติดตั้งแอป ThaiFleet-v2.7.0-android.apk ลงมือถือแล้ว
    echo   - บนมือถือบางรุ่น (OPPO/vivo/Xiaomi) ต้องเปิด "ปิดการตรวจสอบสิทธิ์ / Disable Permission Monitoring" ในตัวเลือกนักพัฒนาด้วย
)
echo.
pause
