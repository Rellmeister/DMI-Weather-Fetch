# DMI HARMONIE-DINI – punktprognos / point forecast

[Svenska](#svenska) · [English](#english)

---

## Svenska

### Vad är det här?

Två små Python-program som hämtar DMI:s väderprognos (modellen **HARMONIE-DINI**, rutnät på cirka 2 km) för **en punkt** och sparar den timme för timme i `dmi_forecast.json`.

Det behövs ingen API-nyckel. Filerna ligger öppet hos DMI.

Så går det till, i vardagliga ord:

1. `dmi_update.py` frågar DMI:s katalog vilka modellkörningar som finns. En modellkörning är en ny omgång prognoser. DMI gör en ny ungefär var tredje timme.
2. Programmet väljer den nyaste körningen där alla timmar från +1 till +24 timmar framåt redan är publicerade.
3. Om din `dmi_forecast.json` redan innehåller den körningen för samma punkt slutar programmet där, utan att hämta något.
4. Annars startar `dmi_stream.py`. Varje prognostimme är en stor GRIB-fil (GRIB är vädertjänsternas filformat) på cirka 600 MB. Filen har en innehållsförteckning (`.index`) som visar var varje väderfält börjar. Programmet hämtar bara de cirka 25 fälten som behövs, ungefär som att bara kopiera de sidor i en bok som man behöver i stället för hela boken.
5. Programmet **wgrib2** läser sedan ut värdet i den rutnätspunkt som ligger närmast din punkt.
6. Den nya filen kontrolleras. Om något är fel läggs den gamla filen tillbaka.

### Det här behöver du

| Vad | Varför | Var |
|---|---|---|
| Python 3.9 eller nyare | kör programmen | https://www.python.org/downloads/ |
| Paketet `requests` | hämtar från internet | `pip install -r requirements.txt` |
| wgrib2 | läser GRIB-filer | se nedan |

**wgrib2** är ett fristående program från NOAA, USA:s väder- och havsmyndighet. Det följer inte med här, eftersom det har egna licensvillkor. Hämta det från källan:

- **Windows:** färdigbyggda versioner finns på https://ftp.cpc.ncep.noaa.gov/tools/wgrib2/Windows10/ (det här är provat med version 3.1.2). Lägg `wgrib2.exe` och alla `.dll`-filer i en mapp som heter `wgrib2` bredvid programmen. Då hittas den automatiskt.
- **Linux och macOS:** `conda install -c conda-forge wgrib2`.
- **Källkoden:** https://github.com/NOAA-EMC/wgrib2.

Om wgrib2 ligger någon annanstans skriver du hela sökvägen i `settings.json` under `"wgrib2"`.

### Välj din punkt

1. Kopiera `settings.example.json` till `settings.json`.
2. Skriv in din latitud och longitud i decimalgrader. Öst är plus och väst är minus. Exempel: Köpenhamns rådhusplats är `55.6761`, `12.5683`. I Google Maps får du koordinaterna genom att högerklicka på platsen.

`settings.json` är din egen fil. Dela den inte om punkten är ditt hem.

**Modellens område:** HARMONIE-DINI täcker en stor del av norra och västra Europa. Provat 21 dec 2026:

- Inom området: Köpenhamn, Helsingfors, Reykjavik, Dublin och Rom.
- Utanför området: Madrid, Aten, Moskva och Tromsø.

Programmet kontrollerar själv punkten med en enda liten fil innan den stora hämtningen börjar. Om punkten ligger utanför stoppar det med ett tydligt besked.

### Köra

```
pip install -r requirements.txt
python dmi_update.py
```

Andra sätt att köra:

```
python dmi_update.py --dry-run           # välj körning, hämta inget stort
python dmi_update.py --hours 12          # bara 12 timmar framåt (mindre data)
python dmi_update.py --lat 55.6761 --lon 12.5683
python dmi_update.py --force             # hämta även om filen redan är aktuell
```

**Datamängd:** en full hämtning (alla cirka 60 timmar) är cirka 10 GB och tar 3–8 minuter på en snabb lina. Hela filerna skulle vara cirka 35 GB. Varje prognostimme kostar cirka 165 MB. Timmarna räknas från modellkörningens start, som brukar vara 2–5 timmar bakåt i tiden. Med `--hours 6` blev det 11 filer och 1,8 GB i provet. Behöver du bara ett dygn framåt sparar `--hours 24` mer än hälften.

**Hur ofta:** att köra en gång i timmen räcker. Programmet hämtar bara när DMI har publicerat något nytt.

- Windows: `schtasks /create /sc hourly /tn DMI-punkt /tr "python C:\sökväg\dmi_update.py"`
- Linux (cron): `7 * * * * cd /sökväg && python3 dmi_update.py`

### Resultatet (`dmi_forecast.json`)

Överst finns uppgifter om körningen, din punkt och `grid_point` (den rutnätspunkt som användes och avståndet dit). Under `forecast` finns en rad per timme, med tider i UTC:

| Fält | Betydelse |
|---|---|
| `temperature_c`, `dewpoint_c` | temperatur och daggpunkt 2 m över mark, °C |
| `relative_humidity_pct` | relativ luftfuktighet, % |
| `wind_speed_ms`, `wind_direction_deg`, `wind_gust_ms` | vind 10 m över mark (m/s, grader) och byvind |
| `pressure_hpa`, `visibility_km` | lufttryck vid havsytan och sikt |
| `cloud_total_pct`, `cloud_low_pct`, `cloud_medium_pct`, `cloud_high_pct` | molnighet, % |
| `cloud_base_m`, `cloud_top_m`, `cloud_top_temperature_c` | molnbas och molntopp |
| `cloud_water_kgm2`, `cloud_ice_kgm2` | molnvatten och molnis |
| `precipitation_mm_1h` | nederbörd under timmen, mm |
| `rain_rate`, `graupel_rate` | regn- och snöhagelintensitet (DMI:s enhet) |
| `solar_radiation_wm2` | solinstrålning, medel under timmen, W/m² |
| `downward_shortwave` | kortvågsstrålning (DMI:s enhet) |
| `cape_jkg`, `cin_jkg` | mått på åskbenägenhet |

Nederbörd och solinstrålning räknas ut som skillnaden mot föregående timme. Den första timmen i en körning har därför inget värde (`null`).

### Vad som är valt och varför

1. **GRIB-filerna i stället för DMI:s punkt-API.** DMI har ett API där man kan fråga efter en punkt (`forecastedr`). Det gav felkoderna 413 (frågan var för stor) och 429 (för många frågor, tjänsten är överbelastad). GRIB-filerna ligger öppet och har fungerat stabilt.
2. **Innehållsförteckning plus delhämtning (HTTP Range) i stället för hela filer.** Hela filerna provades först och övergavs. Nu hämtas bara de fält som behövs, och det sparar cirka 70 % av datamängden.
3. **wgrib2 i stället för ecCodes.** ecCodes är ett annat program som läser GRIB. De två provades mot varandra i september 2026 och gav identiska värden, men en hel hämtning tog **cirka 45 minuter med ecCodes och cirka 5 minuter med wgrib2**. Det är wgrib2 som gör hämtningen användbar i praktiken. Ett wgrib2-anrop läser alla fält för en prognostimme på en gång.
4. **Hämtning direkt i Python i stället för programmet aria2.** Båda provades. Python-vägen behöver inget extra program.
5. **12 samtidiga delhämtningar och 6 prognostimmar parallellt.** 8, 12 och 16 samtidiga hämtningar provades, och 12 valdes. Du kan ändra antalet i `settings.json` om din lina är långsam.
6. **Bara en körning där hela nästa dygn finns.** DMI publicerar filerna en i taget. Katalogen och filerna kan dessutom vara några sekunder osynkade, så varje obligatorisk timme får tre försök. Timmar efter +24 är en bonus: saknas en sådan används körningen ändå.
7. **Närmaste rutnätspunkt, inget medelvärde av flera punkter.** Rutnätet är cirka 2 km, så närmaste punkt ligger alltid inom cirka 1,5 km. Det är enkelt och ger samma resultat varje gång.
8. **Fälten.** De är valda för styrning av uppvärmning: temperatur, fukt, vind, sol, moln och nederbörd, plus några extra fält som DMI har.
9. **Säkerhet vid fel.** Den gamla filen sparas innan hämtningen och läggs tillbaka om den nya inte klarar kontrollen. Resultatet skrivs först till en tillfällig fil och byts sedan in, så att ingen läser en halvfärdig fil.
10. **Nytt i den delade versionen:** inställningsfil, kontroll av att punkten ligger i modellens område, `--hours`, `--dry-run` och stöd för Linux och macOS.

### Vad som är bortvalt i den här kopian och varför

- **Sändning till Home Assistant.** Det kräver en egen adress och nyckel och är personligt.
- **Arkivering och historik.** Den är knuten till originalets mappar och analyser.
- **Huvudprogrammet för väder med SMHI och MET.no, sammanvägning och jämförelse mot egna väderstationer.** Det ligger utanför DMI-hämtningen och hör ihop med egna givare.
- **Schemaläggningen.** Var och en sätter upp den själv, se exemplen ovan.
- **wgrib2.exe och DLL-filerna.** Det är ett utomstående program med egna licenser. Hämta det från källan.
- **Originalets koordinater, sökvägar och ortnamn.** De är privata.
- **Testvarianterna och prestandaproven från september 2026.** De är bara historik.

### Data och ansvar

Prognoserna kommer från DMI:s fria data. Ange **DMI** som källa när du använder eller visar dem, och läs DMI:s villkor för fri data. Programmen levereras som de är, utan garanti.

---

## English

### What is this?

Two small Python programs that fetch DMI's weather forecast (model **HARMONIE-DINI**, ~2 km grid) for **one point** and save it hour by hour in `dmi_forecast.json`. No API key needed: DMI's files are open.

How it works:

1. `dmi_update.py` asks DMI's catalogue which model runs exist (a new run roughly every three hours).
2. It picks the newest run where every hour from +1 h to +24 h ahead is already published.
3. If your `dmi_forecast.json` already holds that run for the same point, it stops: nothing is downloaded.
4. Otherwise `dmi_stream.py` runs. Each forecast hour is a large GRIB file (~600 MB). Its table of contents (`.index`) says where each weather field starts, so only the ~25 needed fields are downloaded with HTTP Range requests.
5. **wgrib2** reads the value at the grid point nearest to your point.
6. The new file is checked. If anything is wrong, the old file is put back.

### Requirements

| What | Why | Where |
|---|---|---|
| Python 3.9+ | runs the programs | https://www.python.org/downloads/ |
| `requests` | downloads | `pip install -r requirements.txt` |
| wgrib2 | reads GRIB | see below |

**wgrib2** is a separate program from NOAA (US weather service). It is not included here because it has its own licence terms. Get it from the source:

- **Windows:** prebuilt at https://ftp.cpc.ncep.noaa.gov/tools/wgrib2/Windows10/ (tested with v3.1.2). Put `wgrib2.exe` and all `.dll` files in a folder named `wgrib2` next to the scripts and it is found automatically.
- **Linux / macOS:** `conda install -c conda-forge wgrib2`.
- **Source code:** https://github.com/NOAA-EMC/wgrib2.

Otherwise give the full path as `"wgrib2"` in `settings.json`.

### Choose your point

Copy `settings.example.json` to `settings.json` and enter latitude and longitude in decimal degrees (east positive, west negative). Example: Copenhagen City Hall Square `55.6761`, `12.5683`. Keep `settings.json` to yourself if the point is your home.

**Model area:** HARMONIE-DINI covers much of northern and western Europe. Tested 21 Dec 2026: inside: Copenhagen, Helsinki, Reykjavik, Dublin, Rome. Outside: Madrid, Athens, Moscow, Tromsø. The program checks your point with one small file before the big download and stops with a clear message if the point is outside.

### Run

```
pip install -r requirements.txt
python dmi_update.py
python dmi_update.py --dry-run      # choose a run, download nothing big
python dmi_update.py --hours 12     # only 12 hours ahead (less data)
python dmi_update.py --lat 55.6761 --lon 12.5683
python dmi_update.py --force        # download even if current
```

**Data volume:** a full fetch (all ~60 hours) is about 10 GB and takes 3–8 minutes on a fast line. The whole files would be about 35 GB. Each forecast hour costs about 165 MB. Hours count from the model run's start, usually 2–5 hours in the past. In the test, `--hours 6` gave 11 files and 1.8 GB.

**How often:** hourly is enough. It only downloads when DMI has published something new. Windows: `schtasks /create /sc hourly /tn DMI-point /tr "python C:\path\dmi_update.py"`. Linux cron: `7 * * * * cd /path && python3 dmi_update.py`.

### Output

Top level: run info, your point, and `grid_point` (grid point used and distance to it). `forecast` holds one row per hour (UTC). Fields are listed in the Swedish table above; names are in English: temperature, dew point, humidity, wind, gust, pressure, visibility, clouds, precipitation per hour, solar radiation (hourly mean W/m²), CAPE/CIN. Precipitation and solar radiation are differences from the previous hour, so the first hour of a run is `null`.

### What was chosen, and why

1. **GRIB files instead of DMI's point API** (`forecastedr`). The API returned 413 (request too large) and 429 (too many requests, overloaded). The GRIB files are open and have been stable.
2. **Table of contents + HTTP Range instead of whole files.** Whole files were tried first and dropped. About 70 % less data.
3. **wgrib2 instead of ecCodes.** Compared side by side in Sept 2026 with identical values, but a full fetch took **about 45 minutes with ecCodes and about 5 minutes with wgrib2**. wgrib2 is what makes this practical. One call reads all fields of a forecast hour.
4. **Plain Python downloads instead of aria2.** Both were tried. Python needs no extra program.
5. **12 parallel Range requests, 6 forecast hours in parallel.** 8, 12 and 16 were tried, and 12 was chosen. Adjustable in `settings.json`.
6. **Only a run where the whole next day is available.** DMI publishes file by file, and catalogue and storage can be seconds out of sync, so each required hour gets three tries. Hours after +24 are a bonus: a missing one does not reject the run.
7. **Nearest grid point, no interpolation.** With a ~2 km grid the nearest point is always within ~1.5 km. Simple and reproducible.
8. **Fields** chosen for heating control: temperature, humidity, wind, sun, clouds, precipitation, plus a few DMI extras.
9. **Safe on failure.** The old file is backed up and restored if the new one fails the checks. Output is written to a temp file and swapped in, so nobody reads a half-written file.
10. **New in the shared version:** settings file, model-area check, `--hours`, `--dry-run`, Linux/macOS support.

### What was left out of this copy, and why

- **Sending to Home Assistant:** needs a personal address and key.
- **Archiving and history:** tied to the original's folders and analyses.
- **The weather master program** (SMHI, MET.no, blending, verification against own weather stations): outside the DMI fetch and tied to own sensors.
- **Scheduling:** set it up yourself (examples above).
- **wgrib2.exe and its DLLs:** a third-party program with its own licences. Get it from the source.
- **The original's coordinates, paths and place names:** private.
- **Test variants and benchmarks from Sept 2026:** history only.

### Data and liability

Forecasts are DMI open data. Credit **DMI** as the source when you use or show them, and see DMI's open-data terms. The software is provided as is, without warranty.
