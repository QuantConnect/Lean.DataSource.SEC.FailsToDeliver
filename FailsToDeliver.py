import sys
import os
import re
import json
import time
import zipfile
import shutil
import requests
import pandas as pd
import numpy as np
from pathlib import Path
from urllib.parse import urlparse

OUT = Path("output/alternative/sec/failstodeliver")
prefixes = ("cnsfails", "cnsp_sec")
base_url = "https://catalog.data.gov/dataset/fails-to-deliver-data"

# --- Extract New Zip's found in URL not saved to Ledger ---
def extract(base_url, out_dir=OUT, ledger_path="previous.json", email="bondquantconnect@gmail.com"):
    OUT = Path(out_dir)
    OUT.mkdir(parents=True, exist_ok=True)
    LEDGER = Path(ledger_path)

    try:
        state = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else {"downloaded": []}
    except Exception:
        state = {"downloaded": []}
    if not LEDGER.exists():
        LEDGER.write_text(json.dumps(state, indent=2), encoding="utf-8")

    S = requests.Session()
    S.headers.update({
        "User-Agent": f"Mozilla/5.0 (compatible; SECDataBot/1.0; +{email})",
        "From": email,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": base_url,
        "Connection": "keep-alive",
    })

    print(f"🔎 fetching harvest metadata list from {base_url}")
    html = S.get(base_url, timeout=30).text

    # find harvest object links like /harvest/object/<uuid>
    harvest_links = re.findall(r'href="/harvest/object/([a-f0-9\-]+)"', html, re.I)
    harvest_links = list(dict.fromkeys(harvest_links))
    print(f"Found {len(harvest_links)} harvest objects")

    zip_urls = []

    for hid in harvest_links:
        meta_url = f"https://catalog.data.gov/harvest/object/{hid}"
        try:
            r = S.get(meta_url, timeout=30)
            r.raise_for_status()
            # find any SEC zip link in the metadata
            found = re.findall(r'https://www\.sec\.gov/files/[^\s"<>]+?\.zip\b', r.text, re.I)
            zip_urls.extend(found)
            time.sleep(0.2)
        except Exception as e:
            print(f"⚠️ failed harvest {hid}: {e}")
            continue

    zip_urls = list(dict.fromkeys(zip_urls))
    print(f"📦 Found {len(zip_urls)} SEC zip files total")

    # download any new ones not in ledger
    for url in zip_urls:
        if url in state["downloaded"]:
            continue
        fn = Path(urlparse(url).path).name or "file.zip"
        fp = OUT / fn
        try:
            time.sleep(0.5)
            r = S.get(url, stream=True, timeout=120)
            if r.status_code == 403:
                r.close()
                r = S.get(url, headers={"Referer": "https://www.sec.gov/files/data/fails-deliver-data/"}, stream=True, timeout=120)
            r.raise_for_status()

            with fp.open("wb") as f:
                for chunk in r.iter_content(262144):
                    if chunk:
                        f.write(chunk)

            if fp.stat().st_size > 0:
                state["downloaded"].append(url)
                LEDGER.write_text(json.dumps(state, indent=2), encoding="utf-8")
                print(f"Downloaded {fn}")
            else:
                fp.unlink(missing_ok=True)
        except Exception as e:
            fp.unlink(missing_ok=True)
            continue

# --- Unzips Files in Directory / Ignores existing finalised .zip's ---
def unZIP(OUT, prefixes):
    for z in OUT.glob("*.zip"):
        if not z.name.lower().startswith(prefixes):
            continue
        with zipfile.ZipFile(z) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                dest = z.parent / Path(info.filename).name
                with zf.open(info) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        z.unlink()

# --- Allows for reading of Pipe Delimiter even if delimiter present in column ---
def fix_lines(path: Path) -> pd.DataFrame:
    for enc in ("utf-8", "cp1252", "latin1"):
        try:
            lines = path.read_text(encoding=enc, errors="replace").splitlines()
            break
        except UnicodeDecodeError:
            continue
    else:
        return pd.DataFrame()

    if not lines:
        return pd.DataFrame()

    header = [h.strip() for h in lines[0].split("|")][:6]
    rows = []

    for ln in lines[1:]:
        parts = [s.strip() for s in ln.split("|")]
        n = len(parts)
        if n == 6:
            row = parts
        elif n == 7:
            parts[4] = f"{parts[4]}-{parts[5]}"
            row = parts[:5] + [parts[6]]
        elif n > 7:
            row = parts[:4] + ["-".join(parts[4:-1]), parts[-1]]
        else:
            continue
        if not row[1].strip():
            continue
        rows.append(row)

    return pd.DataFrame(rows, columns=header)

# --- Main ---
if __name__ == "__main__":
    # Extract new zips (skips previously downloaded ones)
    extract(base_url=base_url, out_dir=OUT)

    # Unzip all available .zip files (new + existing)
    unZIP(OUT, prefixes)

    # Prepare collector
    all_data = []

    # Process each text file
    for p in OUT.iterdir():
        if not p.is_file() or not (p.suffix.lower() == ".txt" or p.suffix == ""):
            continue

        data = fix_lines(p)
        if data.empty:
            continue

        # --- Numeric conversions ---
        for col in ["PRICE", "QUANTITY (FAILS)"]:
            if col in data.columns:
                data[col] = pd.to_numeric(data[col], errors="coerce").fillna(0)
        if "PRICE" in data.columns:
            data = data[data["PRICE"] != 0]

        # --- Filter CUSIPs (must start with '0' - US companies) ---
        if "CUSIP" in data.columns:
            data = data[data["CUSIP"].astype(str).str.startswith("0")]

        # --- Convert date and apply cutoff for previous quarterly released data ---
        if "SETTLEMENT DATE" not in data.columns:
            continue
        data["SETTLEMENT DATE"] = pd.to_datetime(
            data["SETTLEMENT DATE"], errors="coerce", format="%Y%m%d"
        )
        data = data[data["SETTLEMENT DATE"] >= pd.Timestamp("2009-07-01")]

        # --- Calculate date offset ---
        def calc_avail(d: pd.Timestamp):
            if pd.isna(d):
                return pd.NaT
            if d.day <= 15:
                return d + pd.offsets.MonthEnd(0)
            else:
                return (d + pd.offsets.MonthBegin(1)).replace(day=15)

        data["AVAILABLE_DATE"] = data["SETTLEMENT DATE"].apply(calc_avail)

        # --- Calculate total per file ---
        if all(c in data.columns for c in ["PRICE", "QUANTITY (FAILS)"]):
            data["sumFail"] = (data["PRICE"] * data["QUANTITY (FAILS)"]).round(2)
            total_sumfail = data["sumFail"].sum()
        else:
            total_sumfail = 0.0

        latest_date = data["AVAILABLE_DATE"].max()
        if pd.notna(latest_date):
            all_data.append({
                "AVAILABLE_DATE": latest_date,
                "sumFail": round(total_sumfail, 2)
            })

        # Cleanup the processed file
        p.unlink(missing_ok=True)
        print(f"Collapsed {p.name} → {round(total_sumfail, 2)}")

    # --- Merge all collapsed results and update accordingly ---
    merged_zip = OUT / "failstodeliver.zip"

    if all_data:
        new_df = (
            pd.DataFrame(all_data)
            .dropna(subset=["AVAILABLE_DATE"])
            .sort_values("AVAILABLE_DATE")
            .reset_index(drop=True)
        )

        # If previous zip exists, read and append
        if merged_zip.exists():
            import zipfile
            with zipfile.ZipFile(merged_zip, "r") as zf:
                with zf.open("failstodeliver.csv") as f:
                    old_df = pd.read_csv(f, header=None, names=["AVAILABLE_DATE", "sumFail"])

            # ensure both date columns are datetime
            old_df["AVAILABLE_DATE"] = pd.to_datetime(old_df["AVAILABLE_DATE"], errors="coerce")
            new_df["AVAILABLE_DATE"] = pd.to_datetime(new_df["AVAILABLE_DATE"], errors="coerce")

            merged = (
                pd.concat([old_df, new_df], ignore_index=True)
                .drop_duplicates(subset=["AVAILABLE_DATE"])
                .sort_values("AVAILABLE_DATE")
                .reset_index(drop=True)
            )
        else:
            merged = new_df

        # Save to zip without headers
        import zipfile
        with zipfile.ZipFile(merged_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            csv_bytes = merged.to_csv(index=False, header=False).encode("utf-8")
            zf.writestr("failstodeliver.csv", csv_bytes)

        print(f"Updated {merged_zip.name} — {len(merged)} rows total")
    else:
        print("No data after July 2009 found.")
