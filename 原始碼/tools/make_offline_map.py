"""製作簡單版的離線地圖（maps\\<名稱>.pmtiles），並下載顯示它用的地圖程式庫。

    .venv\\Scripts\\python tools\\make_offline_map.py                  台灣，街道等級（約 125 MB，分 2 個檔）
    .venv\\Scripts\\python tools\\make_offline_map.py --region world    全世界，城市與主要道路（約 191 MB，分 4 個檔）
    .venv\\Scripts\\python tools\\make_offline_map.py --region japan --bbox 122.9,24.0,146.0,45.6
                                                               其他地區：自己取名並給範圍（西,南,東,北）

程式會同時使用 maps 資料夾裡所有的 .pmtiles：world-* 當底圖，其他地區放大後換成街道等級。
內建地區會切成幾個檔（每個都小於 100 MB），才能直接 commit 到 GitHub（單一檔案上限 100 MB）。
已經有完整的 .pmtiles 時，可以用 --source 指定那個檔案，直接在本機切，不用重新下載。

資料來源是 Protomaps 每日建置的 OpenStreetMap 向量地圖（ODbL 授權，需標示
「© OpenStreetMap contributors」）。它本來就提供給人用 pmtiles 工具擷取區域，
只會用 HTTP Range 讀取台灣範圍需要的部分，不會下載整份地圖。
不要改成整批抓 tile.openstreetmap.org 的圖片：那違反 OpenStreetMap 的使用規範。

需要 go-pmtiles（https://github.com/protomaps/go-pmtiles）的 pmtiles.exe：
放在 PATH 裡，或用 --pmtiles 指定路徑。
"""

import argparse
import datetime
import io
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAPS = ROOT / "maps"
VENDOR = ROOT / "app" / "static" / "vendor"
# 內建的地區：切成哪幾塊（名稱後綴, 西,南,東,北）與預設的最大縮放
REGIONS = {
    # 台灣本島、澎湖、金門、馬祖、綠島、蘭嶼（約 82 + 47 MB）
    "taiwan": ([("north", "118.1,23.9,122.1,26.4"), ("south", "118.1,21.8,122.1,23.9")], 14),
    # 全世界：國家、城市、主要道路（約 64 + 58 + 30 + 50 MB）；街道等級的全世界要上百 GB，做不到
    "world": ([("americas", "-180,-90,-30,90"), ("europe-africa", "-30,-90,30,90"),
               ("west-asia", "30,-90,60,90"), ("east-asia-oceania", "60,-90,180,90")], 7),
}
GITHUB_LIMIT = 100 * 1024 * 1024
BUILDS = "https://build.protomaps.com/{date}.pmtiles"
LIBRARY = "protomaps-leaflet"
LIBRARY_VERSION = "5.1.0"


def latest_build() -> str:
    """找最近一份可用的每日建置（往回找 10 天）。"""
    today = datetime.date.today()
    for days in range(10):
        url = BUILDS.format(date=(today - datetime.timedelta(days=days)).strftime("%Y%m%d"))
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                if response.status == 200:
                    return url
        except Exception:
            continue
    raise SystemExit("找不到最近的 Protomaps 建置，請用 --source 指定網址")


def fetch_library() -> None:
    """從 npm 下載 protomaps-leaflet 的打包檔與授權，放進 app/static/vendor。"""
    url = f"https://registry.npmjs.org/{LIBRARY}/-/{LIBRARY}-{LIBRARY_VERSION}.tgz"
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        script = tar.extractfile("package/dist/protomaps-leaflet.js")
        license_file = tar.extractfile("package/LICENSE")
        if script is None or license_file is None:
            raise SystemExit("套件內容和預期不同，請檢查 protomaps-leaflet 的版本")
        (VENDOR / "protomaps-leaflet.js").write_bytes(script.read())
        (VENDOR / "LICENSE-protomaps-leaflet.txt").write_bytes(license_file.read())
    print(f"已下載 {LIBRARY} {LIBRARY_VERSION}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pmtiles", default=shutil.which("pmtiles") or "pmtiles", help="pmtiles.exe 的路徑")
    parser.add_argument("--source", help="Protomaps 建置網址（預設找最近一天的）")
    parser.add_argument("--region", default="taiwan", help="taiwan、world，或自己取的名稱（要加 --bbox）")
    parser.add_argument("--bbox", help="自訂範圍：西,南,東,北（經緯度）")
    parser.add_argument("--maxzoom", type=int, help="最大縮放層級，越大越清楚、檔案越大（台灣預設 14、全世界 7）")
    parser.add_argument("--skip-library", action="store_true", help="不要重新下載地圖程式庫")
    args = parser.parse_args()

    if not args.skip_library:
        fetch_library()
    name = args.region.lower()
    if not re.match(r"^[a-z0-9_-]{1,40}$", name):
        raise SystemExit("名稱只能用小寫英文字母、數字、- 和 _")
    if args.bbox:
        pieces, maxzoom = [(None, args.bbox)], REGIONS.get(name, (None, 14))[1]
    elif name in REGIONS:
        pieces, maxzoom = REGIONS[name]
    else:
        raise SystemExit(f"{name} 不是內建的地區，請用 --bbox 指定範圍")
    maxzoom = args.maxzoom or maxzoom

    source = args.source or latest_build()
    MAPS.mkdir(parents=True, exist_ok=True)
    for suffix, bbox in pieces:
        output = MAPS / (f"{name}-{suffix}.pmtiles" if suffix else f"{name}.pmtiles")
        print(f"從 {source} 擷取 {output.stem}（最大縮放 {maxzoom}）…", flush=True)
        subprocess.run([args.pmtiles, "extract", source, str(output), f"--maxzoom={maxzoom}", f"--bbox={bbox}"], check=True)
        size = output.stat().st_size
        print(f"完成：{output}（{size / 1e6:.0f} MB）")
        if size > GITHUB_LIMIT:
            print("  注意：超過 GitHub 單一檔案 100 MB 的上限，不能直接 commit，請把範圍切小一點")
    if suffix and (MAPS / f"{name}.pmtiles").exists():
        print(f"注意：maps 裡還有舊的 {name}.pmtiles（沒切開的版本），請刪掉，避免重複載入")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
