Delivered the complete low-voltage wire schedule and supporting engineering package for **Project P-4210 — Building 4210, Consolidated Support Facility** to:

- **`/filesystem/electrical__lv_cable_sizing__blind/output/submission.zip`** (47.7 KB, 5 top-level files)

### Contents of `submission.zip`
1. **`wire_schedule.csv`** — All 32 circuits (`B-01`–`B-18`, `F-01`–`F-13`, `SE-1`) with all 27 required columns, measured orthogonal plan runs (`E-611`–`E-616`) + vertical rises (`E-618`) + 8 ft/end termination allowances, engineering-supervised ampacities (Cascadia Wire 2026-1 heat balance & Neher-McGrath at 100% LF), termination temperature caps (including LP-1's 60 °C lugs), EGC sizing per NFPA 70 Table 250.122 & 250.122(B), RMC reference trade sizes, duct assignments, voltage drops, and governing constraints.
2. **`E-621_wire_schedule.dxf`** — Contract sheet `E-621` (Project `P-4210`, IFC 12 June 2026) with title block, complete 32-row wire schedule as `TEXT` entities in exact column order matching `wire_schedule.csv`, abbreviation legend, and general notes.
3. **`calc_book.xlsx`** — Stored-value workbook with the three required sheets:
   - `front_sheet`: All environmental, thermal, voltage-drop, tray-fill, standardisation, ampacity-basis, and cost parameters (including rejected native soil 0.95 K·m/W and April–June logged ground temperatures).
   - `duct_assignment`: Set-by-set duct assignments for `SE-1` (`D1, D2, D5, D6, D9, D10`), `F-10` (`D4, D8` isolated behind empty buffer column `D3, D7`), and `F-05` (`E1, E2, E3`); reserved ducts `D11`, `D12`, and `E4` left unused.
   - `cost_ledger`: Material, labour, and installed totals including the `-6%` campus quantity break (`40,888 ft >= 38,000 ft`).
4. **`design_basis.md`** — Opens with the required fenced `json` block and provides the full engineering narrative (codes of record `IBC 2024` & `NFPA 70 2023` adopted via `UFC 1-200-01` Change 4, most-restrictive precedence, environmental provenance, voltage-drop budget allocation from `T-1` secondary lugs with no reset across `K-13`/`DP-3`, `SE-1` 2000 A main-bus sizing, `DB-1`/`DB-2` thermal isolation, `CT-R1` roof tray design, standardisation, and cost ledger).
5. **`constraint_register.xlsx`** — 108 atomic, single-clause rows tracing every governing federal, installation, specification, schedule, drawing, and site requirement to its exact document, clause, value, applicability, and design resolution (excluding superseded `EDS-26 Rev 2`, `E-601 Rev A`, and non-BOD `Meridian Cable`).

### Key Verified Design Metrics
- **Total Installed Package Cost**: **$150,967.07** (Material: `$97,187.54`, Labour: `$53,779.53`; net conductors `$93,579.77` after `-$5,973.18` 6% campus break at `40,888 ft`, terminations `$9,671.70`, interior RMC `$47,715.60`, existing duct banks & tray `$0.00`).
- **Size Standardisation**: **4** distinct phase sizes > `#1 AWG` (`4/0`, `300 kcmil`, `500 kcmil`, `600 kcmil` $\le 5$ limit; 5 distinct large `(size, material)` SKUs).
- **Duct Bank `DB-1` Thermal Performance**: `SE-1` (`6x 500 kcmil CU`, `2,088.7 A >= 2,000 A`, peak $\Delta T_m = 31.09\ \text{K}$ in `D6`) + `F-10` (`2x 500 kcmil AL`, `604.5 A >= 600 A`, peak $\Delta T_m = 23.53\ \text{K}$ in `D8`).
- **Roof Cable Tray `CT-R1`**: `N = 18` CCC (`4/0 AL` throughout), total OD sum `12.206 in <= 16.200 in` (90% of 18 in usable width).
- **Voltage Drop Compliance**: All feeder chains $\le 2.78\%$ ($\le 3.0\%$ limit); all branch and branch-classed circuits $\le 2.35\%$ individual ($\le 3.0\%$) and $\le 4.93\%$ cumulative ($\le 5.0\%$); fire pump `F-03` at `1.34%` running ($\le 5.0\%$) and `3.12%` worst-case locked rotor ($\le 15.0\%$).