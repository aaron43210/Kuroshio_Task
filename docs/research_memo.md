# Research Memo: Plant Copilot for Hamra Polymers (Ras Al Khaimah)

Verified 7 December 2026. Every value below is stored in a config file next to its source link
(`config/sites/rak.yaml`, `config/thresholds.yaml`, `config/reference.yaml`). The code holds no researched numbers.

## 1. Tariff (Ras Al Khaimah, EtihadWE)

| Item | Value | Source |
|---|---|---|
| Industrial tariff | 40 fils + 4 fils surcharge = **0.44 AED/kWh**, flat | [EtihadWE tariff page](https://etihadwe.ae/en/About/Pages/Tariff.aspx) (official, no effective date) |
| Incentive tariff 32 to 26 fils | only above 10,000 MWh/month. This plant uses about 70 MWh in 4 weeks, so it **does not apply** | [EtihadWE news, June 2024](https://etihadwe.ae/en/mediacenter/pages/NewsDetails.aspx?itemId=897), [MoIAT](https://moiat.gov.ae/en/media-center/news/2024/09/24/logo-moiat) |
| VAT | 5 %, shown separately and not inside the energy cost | UAE federal VAT |

The tariff is stored as slabs (`[{up_to_kwh, aed_per_kwh}]`), so one flat slab (RAK) and two slabs (Dubai) use
the same code. Idle cost uses the **marginal** rate (the price of the last kWh in the month). Removing idle
energy saves at that rate, not at the average rate.

## 2. Grid emission factor (Scope 2, location-based, GHG Protocol)

| Source | kg CO2/kWh | Year | Use |
|---|---|---|---|
| [EWEC Statistical Report 2024](https://ewec.ae/uploads/mediakit/0.58528900%201756278840/Statistical%20Report%202024.pdf) | **0.243** | 2024 | **RAK main value**: EtihadWE buys most of its power from EWEC ([MEES 2024](https://mees.com/2024/6/21/power-water/powering-the-uaes-northern-emirates/c5293210-2fd5-11ef-ad6c-17a3a40edce0)) |
| [DEWA Integrated Report 2024](https://feeds.dfm.ae/documents/2025/Mar/11/234e2cf3-a69a-47f0-820e-8a710606a59c/DEWA%20Integrated%20Repo.pdf) | 0.4045 (CO2e) | 2024 | Dubai site, and a sensitivity check for RAK |
| [Ember via Our World in Data](https://ourworldindata.org/grapher/carbon-intensity-electricity) | 0.4675 (CO2e) | 2024 | life-cycle basis, comparison only |
| [UAE LT-LEDS](https://unfccc.int/sites/default/files/resource/UAE_LTLEDS.pdf) | 0.55 | 2019 | **rejected**: out of date (before Barakah nuclear and large-scale solar) |

The three current sources differ by almost 2x: 0.243 vs 0.4675. The reason is scope. EWEC counts only
generation (nuclear-heavy), while Ember counts the life cycle. The carbon tool always says which factor it used
(`ef_id`), so a reader can redo the number with another factor. Method: [GHG Protocol Scope 2 Guidance](https://ghgprotocol.org/sites/default/files/2023-03/Scope%202%20Guidance.pdf).

## 3. Unbalance thresholds and their standards

| Limit | Standard | Used as |
|---|---|---|
| Voltage unbalance at the motor <= 1 %, derate above | NEMA MG-1 14.36 ([DOE Motor Tip Sheet 7](https://www.energy.gov/sites/prod/files/2014/04/f15/eliminate_voltage_unbalanced_motor_systemts7.pdf)) | warning at 1 % |
| Negative sequence <= 1 % long term, <= 1.5 % for a few minutes | [IEC 60034-1:2010 cl. 7.2.1.1](https://law.resource.org/pub/us/cfr/ibr/inc/iec/iec.60034-1.2010.pdf) | supports the 1 % warning |
| Above 5 % operation not recommended | NEMA MG-1 14.36 ([ABB note](https://library.e.abb.com/public/772bbffb5d6f41ffb88fc5d9da927dfd/LVD-EOTKN113U-EN_Three_Phase_Voltage_Imbalance_A.pdf)) | context in explanations |
| Supply voltage <= 2 % (95 % of 10-minute values in a week) | EN 50160 / ADDC ER10 ([phasetophase](https://phasetophase.nl/book/book_2_11.html)) | critical at 2 %; "supply" when 3 or more machines see it |
| Current unbalance is 6 to 10 times voltage unbalance; <= 10 % | **guidance, not a standard**: DOE Tip Sheet 7, [EASA](https://www.pumpsandsystems.com/roi-motor-maintenance-measurements) | warning 5 %, critical 10 %, only above 30 % load and when the voltage is balanced |

The meter gives no phase angles, so unbalance is the **PVUR**: the largest deviation from the average,
divided by the average. It agrees with the NEMA and IEC definitions below 5 %
([Girigoudar, Molzahn, Roald 2019](https://molzahn.github.io/pubs/girigoudar_molzahn_roald-2019.pdf)).
One alert needs at least 3 bad 10-minute pieces in a row (30 minutes), so one noisy reading never raises an alert.

## 4. What "idle" means per machine

A machine is **off** below `off_below_kw` and **running** above `run_above_kw`. In between it is **idle**: it
draws power but makes no product. An idle stretch shorter than 10 minutes between two running stretches
counts as running, because it is a pause in production.

| Machine | Rated kW (assumed) | Idle band | Basis |
|---|---|---|---|
| Extrusion line | 110 | 3 to 38.5 kW: heaters holding, screw stopped | assumption, [Tangram plastics guide](https://tangram.co.uk/wp-content/uploads/Energy-and-Sustainability-Topics-Energy-management-in-plastics-processing.pdf) |
| Air compressor | 37 | 2 to 12.95 kW (15 to 35 %): unloaded | [DOE Compressed Air Sourcebook](https://www.energy.gov/sites/prod/files/2016/03/f30/Improving%20Compressed%20Air%20Sourcebook%20version%203.pdf) |
| Chiller | 75 | 2 to 18.75 kW: fans and pump on, compressor off | assumption |
| Hydraulic press | 45 | 2 to 18 kW: pump on, no stroke | assumption |
| Cooling pump | 22 | **on while the extruder is not running** | Tangram logic: a pump that cools nothing is waste |

## 5. What 40-second readings cannot detect

| Cannot detect | Why | Sensor needed |
|---|---|---|
| Inrush current, voltage sags and swells | last milliseconds to seconds; dips are measured as one-cycle RMS refreshed every half cycle ([IEC 61000-4-30](https://webstore.ansi.org/preview-pages/IEC/preview_iec61000-4-30%7Bed4.0%7Den.pdf), [Fluke on Class A](https://www.fluke.com/en-gb/learn/blog/power-quality/what-does-the-iec-61000-4-30-class-a-standard-mean-to-me)) | power-quality analyser (IEC 61000-4-30 Class A) |
| Harmonics, flicker | need the waveform: harmonics are measured up to 9 kHz ([IEC 61000-4-7](https://webstore.iec.ch/preview/info_iec61000-4-7%7Bed2.0%7Den_d.pdf)) | power-quality analyser |
| Bearing faults, misalignment | need vibration data; [ISO 20816-3](https://www.iso.org/standard/78311.html) rates overall severity but says it does not diagnose bearings (that needs envelope / high-frequency analysis) | vibration sensor |
| Broken rotor bars | show as current sidebands at f(1 ± 2s), close to 50 Hz: needs kHz current sampling ([MCSA, MIT](https://emsg.mit.edu/wp-content/uploads/2024/09/18_Nonintrusive_Motor_Current_Signature_Analysis.pdf), [review, PMC](https://pmc.ncbi.nlm.nih.gov/articles/PMC6719952)) | high-rate current sampling |
| Winding temperature | not electrical | PT100 / thermal camera |
| Anything shorter than about 80 s | an event needs at least two readings | faster meter interval |

Each value is a 40-second average (assumption A4), so energy is an estimate, and any spike shorter than
40 s is averaged away. The chat refuses these questions and names the sensor that would answer them.

## 6. What I could not find

- The EtihadWE incentive band details and the effective date of the 40-fils rate.
- Any demand (kW) or meter charge for RAK industrial customers. None is modelled; the README states this.
- A RAK-specific grid emission factor. EWEC is used, with DEWA and Ember kept as comparisons.
- Real machine data for this plant. Rated kW and idle bands are assumptions, stored in `config/machines.yaml`.

## 7. Dubai: what changes

DEWA monthly slabs: 23 fils up to 10,000 kWh, then 38 fils, plus a 6 fils fuel surcharge
([Executive Council Resolution 16/2011](https://dlp.dubai.gov.ae/Legislation%20Reference/2011/Executive%20Council%20Resolution%20No.%20(16)%20of%202011.html)).
Emission factor: DEWA 0.4045. No code changes: add `config/sites/dubai.yaml`, set `SITE=dubai`, and run `python -m services.ingest.cli reprice`.
