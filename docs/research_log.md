# Research Log

Research was done on 7 December 2026 with web search and fetch, using an AI research assistant, and checked by me.
The final values are in `docs/research_memo.md`. This log records how they were found.

## 1. What I searched (grouped by question)

**Tariff (RAK and Dubai)**
- `Ras Al Khaimah industrial electricity tariff fils per kWh Etihad Water and Electricity 2025`
- `Etihad Water Electricity industrial tariff 32 fils 26 fils consumption bands MWh Make it in the Emirates`
- `etihadwe tariff electricity commercial industrial fils kWh`
- `DEWA commercial industrial electricity tariff slabs fils per kWh fuel surcharge 6.5 fils`
- `DEWA fuel surcharge 2026 fils per kWh electricity`
- Pages read: the EtihadWE tariff page, EtihadWE news item 897, WAM, Zawya, Arabian Business, Lexis UAE, MoIAT,
  the DEWA slab page, Dubai Executive Council Resolution 16/2011, and two DEWA-bill explainer blogs.

**Grid emission factor**
- `UAE grid emission factor kgCO2/kWh 2024 IEA IGES EWEC`
- `EWEC carbon intensity kgCO2/kWh 2024 Abu Dhabi grid emission`
- `DEWA sustainability report 2024 grid emission factor kgCO2e/kWh`
- `IFI harmonised grid emission factor dataset UNFCCC United Arab Emirates combined margin tCO2/MWh`
- `EWEC supplies electricity to Etihad Water and Electricity northern emirates power purchase agreement interconnection`
- `UAE National Inventory Report 2024 OR BTR electricity grid emission factor`
- `GHG Protocol Scope 2 Guidance location-based method grid average emission factor pdf`
- Pages read: the EWEC Statistical Report 2024, the DEWA Integrated Report 2024, Ember, Our World in Data, Climatiq,
  the UNFCCC harmonised dataset, and MEES on the northern emirates' power supply.

**Unbalance standards**
- `NEMA MG-1 voltage unbalance 1% derating IEC 60034-1 negative sequence current unbalance limit`
- `DOE motor tip sheet 7 eliminate voltage unbalance current unbalance 6 to 10 times`
- `IEC 60034-1 negative sequence voltage 1% long period 1.5% short period clause 7.2.1`
- `EN 50160 supply voltage unbalance 2% 95% 10 min mean values negative sequence week`
- `Abu Dhabi OR Dubai distribution code voltage unbalance negative phase sequence limit percent`
- `"NEMA" "2%" voltage unbalance myth OR misconception MG-1 1% motor terminals`
- `EASA current unbalance motor 10% voltage unbalance rule of thumb`
- Pages read: the IEC 60034-1:2010 text, DOE Tip Sheet 7, the ABB technical note, NREL 27832, ADDC ER10, the Schneider
  EN 50160 note, EASA, Pumps & Systems, and Girigoudar et al. 2019.

**Idle per machine and the limits of 40 s data**
- `compressed air unloaded power percentage full load DOE sourcebook load/unload 15-35%`
- `Tangram "energy efficiency in plastics processing" barrel heaters extruder share of energy idle`
- `hydraulic press idle power consumption percentage of rated no stroke pump idling study`
- `air-cooled screw chiller part load power at minimum load fans pumps idle percentage process chiller plastics`
- `motor current signature analysis bearing fault sampling frequency kHz required broken rotor bar sidebands paper`
- `IEC 61000-4-30 class A 10/12 cycle 150/180 cycle 10 minute aggregation unbalance voltage dip half-cycle RMS`
- Pages read: the DOE Compressed Air Sourcebook, the Tangram plastics guide, a Wrexham extrusion energy paper,
  PlasticsToday, MetalForming, FourJaw, and Fluke class A.

**Shift pattern for the test data**
- `UAE private sector weekend Saturday Sunday 2022 MOHRE Friday half day`
- `UAE labour law ... working hours 8 hours 48 per week Federal Decree-Law 33 of 2021`

## 2. Sources I rejected

| Source | Said | Why rejected |
|---|---|---|
| ADDC (Abu Dhabi) tariff | Abu Dhabi industrial rates | wrong emirate: RAK is served by EtihadWE |
| UAE LT-LEDS 2019 | 0.55 t CO2/MWh national baseline | out of date: before Barakah nuclear and large-scale solar |
| Tractian web glossary | "NEMA allows 2 % voltage unbalance" | conflicts with NEMA MG-1 via DOE, NREL and ABB (1 % at the motor). 2 % is the EN 50160 supply limit |
| Climatiq factors | aggregated UAE factors | a secondary aggregator; used the primary reports (EWEC, DEWA) instead |
| DEWA-bill explainer blogs (propertyfinder, egsh) | residential slabs and surcharges | not official; used only to find the official resolution |
| EtihadWE 32 to 26 fils incentive | an industrial rate | real, but applies only above 10,000 MWh/month. This plant uses about 70 MWh in 4 weeks |

## 3. What an AI tool told me that was wrong

1. **Tariff 0.32 AED/kWh.** The first research summary said the plant pays 0.32 AED/kWh under the 2024
   industrial scheme. That rate is the top of the incentive band, which needs more than 10,000 MWh a month.
   The plant uses about 100 times less. Reading the EtihadWE tariff page directly gave 40 fils + 4 fils
   surcharge = **0.44 AED/kWh**. If not caught, every cost and saving would have been about 27 % too low.
2. **"NEMA 2 %".** One AI summary repeated a web glossary that NEMA allows 2 % voltage unbalance. NEMA MG-1 14.36
   says 1 % at the motor terminals, with derating above it. The 2 % figure is the EN 50160 supply limit. Both are
   now used, each for its own case: warning 1 % (motor), critical 2 % (supply).
3. **Emission factor 0.55.** The first summary offered the 2019 national baseline as "the UAE factor". It is
   out of date. EWEC's 2024 report gives 0.243 for the grid that supplies RAK.
4. **A Groq model that my account did not have.** When the first model hit its daily limit, the coding assistant
   suggested `llama-3.3-70b-versatile`. The API answered `NotFoundError`. Listing the models on the account
   (`GET /models`) showed which ones exist. The model is now a setting (`LLM_MODEL`), checked against that list.
5. **The copilot itself: "the 40 % alert threshold".** Asked why the cooling pump ranks first, the LLM wrote that
   unbalance "exceeds the 40 % alert threshold". The tool had said the alert *adds 40 risk points*; the limit is
   10 %. The number check passed, because 40 was in the tool result. Two fixes: the tool now writes "adds 40 risk
   points" and "against a limit of 5.0 %", and the number check now compares units, so "40 %" is refused when the
   tool gave 40 points (regression test in `tests/test_sandbox.py`).
6. **The copilot returned an empty answer.** Asked "Why were there voltage alerts on 17 November?", gpt-oss called
   `get_alerts` and then ended its turn with no text (284 output tokens, all hidden reasoning). The chat loop now
   asks once more for the written answer (test `test_empty_answer_is_asked_for_once_more`).
7. **My own eval was wrong, not the copilot.** The savings question failed: the tool said AED 33,580 a year, the
   pandas "truth" said 37,360. The truth counted each idle run from the busy piece before it, so it started saving
   after 20 minutes instead of 30. Fixed in `eval/run_eval.py`; truth and tool now agree to the cent.

Lesson: for every number an AI tool gave, I opened the primary source and checked the figure and its conditions
(who it applies to, which year, which scope). Errors 1-3 were the right number from the wrong condition; error 5 was
the right number with the wrong unit, which is why the number check now looks at units too.
