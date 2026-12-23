"""打包成可發佈的桌面版（Windows 64 位元）。

    .venv\\Scripts\\python -m pip install -r requirements-build.txt
    .venv\\Scripts\\python tools\\build_exe.py

輸出 dist\\pikmin_ios_vpn-Windows.zip，解壓縮後開啟 pikmin_ios_vpn.exe 即可使用。
加上 --wireless 另外打包無線版：dist\\pikmin_ios_vpn-Wireless-Windows.zip（pikmin_ios_vpn-Wireless.exe）。
加上 --simple 打包簡單版：單一執行檔 pikmin_ios_vpn-Simple.exe，只用傳輸線、插上自動連線。
輸出 dist\\pikmin_ios_vpn-Simple-Windows.zip，解壓後是「pikmin_ios_vpn簡單版」資料夾：
exe、使用說明、Apple Devices 下載捷徑、maps 離線地圖，授權條款收在子資料夾。
發佈方式：把這個資料夾和程式碼（「原始碼」資料夾）一起 commit 到公開 repo。
"""

import importlib.metadata
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

# 執行時才動態載入、PyInstaller 看不出來的套件
COLLECT = ["pymobiledevice3", "pmd_pytcp", "pmd_net_addr", "pmd_net_proto", "pytun_pmd3", "developer_disk_image",
           "apple_symbols", "ipsw_parser", "pyimg4", "webview"]
SIMPLE_FOLDER = "pikmin_ios_vpn簡單版"
APPLE_DEVICES_URL = "https://apps.microsoft.com/detail/9NP83LWLPZ9K"
# 簡單版直接 commit 在公開 repo：執行檔資料夾和「原始碼」資料夾放在一起（GPL-3.0 要求提供原始碼）
SIMPLE_REPO = "https://github.com/jjjjeeerry0406/pikmin_fly_ios"
EXCLUDE = ["tkinter", "matplotlib", "pytest", "playwright", "PyInstaller", "numpy"]
SOURCE = ["app", "tests", "tools", "README.md", "LICENSE", "requirements.txt", "requirements-dev.txt",
          "requirements-build.txt", "start.bat", "start-simple.bat", "remote-test.bat", "AGENTS.md", "CLAUDE.md"]

# 下載的 zip 解壓後檔案會帶「來自網路」標記，.NET 預設拒絕載入；這是微軟提供的正式設定
CONFIG = """<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <runtime>
    <loadFromRemoteSources enabled="true"/>
  </runtime>
</configuration>
"""


def draw_icon(path: Path) -> None:
    image = Image.new("RGBA", (1024, 1024))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((32, 32, 992, 992), 220, fill="#1668dc")
    draw.ellipse((292, 180, 732, 620), fill="white")
    draw.polygon([(318, 500), (706, 500), (512, 850)], fill="white")
    draw.ellipse((422, 310, 602, 490), fill="#1668dc")
    image.resize((256, 256), Image.LANCZOS).save(path, sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])


def write_licenses(path: Path) -> None:
    """列出一起發佈的第三方套件與授權條款。"""
    parts = ["pikmin_ios_vpn 使用下列第三方套件，各依其授權條款發佈。\n"]
    for dist in sorted(importlib.metadata.distributions(), key=lambda d: d.metadata["Name"].lower()):
        meta = dist.metadata
        if meta["Name"].lower() in ("pip", "setuptools", "pytest", "playwright", "pyinstaller"):
            continue
        license_name = meta.get("License-Expression") or (meta.get("License") or "").strip().split("\n")[0] or "見下方或專案頁面"
        parts.append(f"{'=' * 70}\n{meta['Name']} {dist.version}\n授權：{license_name}\nhttps://pypi.org/project/{meta['Name']}/{dist.version}/\n")
        for file in dist.files or []:
            if file.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE")) and ".dist-info" in str(file):
                parts.append(Path(dist.locate_file(file)).read_text(encoding="utf-8", errors="replace"))
    path.write_text("\n".join(parts), encoding="utf-8")


def main(wireless: bool = False, simple: bool = False) -> None:
    name = "pikmin_ios_vpn-Simple" if simple else "pikmin_ios_vpn-Wireless" if wireless else "pikmin_ios_vpn"
    build = ROOT / "build" / name  # 兩個版本各用自己的暫存資料夾，互不覆蓋
    # 簡單版給完全不懂程式的人：解壓後得到一個看得懂的中文資料夾，整個資料夾就是程式
    output = DIST / "exe" / (SIMPLE_FOLDER if simple else name)
    archive = DIST / f"{name}-Windows.zip"
    build.mkdir(parents=True, exist_ok=True)
    if simple and output.exists():
        shutil.rmtree(output)  # 清掉上次的輸出，避免舊版留下的檔案混進資料夾
    icon = build / "pikmin_ios_vpn.ico"
    draw_icon(icon)
    entry = build / f"{name}.py"
    entry.write_text(f"import sys\nfrom app.desktop import main\nsys.exit(main(wireless={wireless}, simple={simple}))\n", encoding="utf-8")

    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile" if simple else "--onedir", "--windowed", "--log-level", "ERROR",
               "--name", name, "--icon", str(icon), "--paths", str(ROOT),
               "--distpath", str(output if simple else output.parent), "--workpath", str(build), "--specpath", str(build),
               "--add-data", f"{ROOT / 'app' / 'static'};app/static"]
    for package in COLLECT:
        command += ["--collect-all", package]
    for module in EXCLUDE:
        command += ["--exclude-module", module]
    print("打包中…", flush=True)
    subprocess.run(command + [str(entry)], check=True)

    (output / f"{name}.exe.config").write_text(CONFIG, encoding="utf-8")
    legal = output  # 授權檔放的位置
    source_zip = output / "原始碼.zip"
    if simple:
        shutil.copy2(ROOT / "docs" / "簡單版說明.txt", output / "使用說明（請先看）.txt")
        (output / "下載 Apple Devices.url").write_text(
            f"[InternetShortcut]\nURL={APPLE_DEVICES_URL}\n", encoding="utf-8")  # 文字模式在 Windows 會自動轉成 \r\n
        legal = output / "授權條款"  # 收進子資料夾，資料夾第一層只留使用者要用的東西
        legal.mkdir()
        source_zip = None  # 原始碼放在 repo 的「原始碼」資料夾，不另外壓縮
        # 離線地圖檔很大，放在 exe 旁邊而不是包進單一執行檔，啟動才不會變慢
        offline_maps = sorted((ROOT / "maps").glob("*.pmtiles"))
        if offline_maps:
            (output / "maps").mkdir(exist_ok=True)
            for offline_map in offline_maps:
                shutil.copy2(offline_map, output / "maps" / offline_map.name)
        else:
            print("注意：maps 資料夾沒有離線地圖，這次打包不含離線地圖（先執行 tools\\make_offline_map.py）")
    else:
        shutil.copy2(ROOT / "docs" / "使用說明.txt", output / "使用說明.txt")
        shutil.copy2(ROOT / "docs" / "手機網頁操控說明.txt", output / "手機網頁操控說明.txt")
    if wireless and not simple:
        shutil.copy2(ROOT / "docs" / "無線配對說明.txt", output / "無線配對說明.txt")
    notice = (ROOT / "docs" / "來源與授權.txt").read_text(encoding="utf-8")
    if simple:
        old = "完整原始碼在「原始碼.zip」。"
        assert old in notice, "來源與授權.txt 的原始碼說明改過了，請一起更新 build_exe.py"
        notice = notice.replace(old, f"完整原始碼在\n  {SIMPLE_REPO}\n  的「原始碼」資料夾。")
    (legal / "來源與授權.txt").write_text(notice, encoding="utf-8")
    shutil.copy2(ROOT / "LICENSE", legal / "LICENSE.txt")
    write_licenses(legal / "第三方授權.txt")
    # GPL-3.0 要求發佈執行檔時一併提供原始碼
    if source_zip:
        with zipfile.ZipFile(source_zip, "w", zipfile.ZIP_DEFLATED) as z:
            for item in SOURCE + ["docs"]:
                path = ROOT / item
                if not path.exists():
                    continue
                for file in [path] if path.is_file() else sorted(path.rglob("*")):
                    if file.is_file() and "__pycache__" not in file.parts:
                        z.write(file, file.relative_to(ROOT))

    print("壓縮中…", flush=True)
    shutil.make_archive(str(archive.with_suffix("")), "zip", output.parent, output.name)
    print(f"完成：{archive}（{archive.stat().st_size / 1e6:.0f} MB）")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(wireless="--wireless" in sys.argv[1:], simple="--simple" in sys.argv[1:])
