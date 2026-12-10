Delivered `/filesystem/final_batch4__mechanical_task3_ct_heat_lcc__blind/output/submission.zip` containing all 8 required files:

- `CT_SCHEDULE_CUP.dxf`, `CT_SCHEDULE_ANNEX.dxf`, `CT_SCHEDULE_LAB.dxf` — R2010 DXF sheets in feet using `M-401 Revision C` plan coordinates, with `M-CTWR-SCHD` cell and plant schedule tags, `M-CTWR-PLAN` closed cell support-frame rectangles (meeting all `VD-01` clearances, `S-401 Revision C` framing zone limits and seam restrictions, and `GSA PBS-P100` Table 5.2 25 ft OAI separations), and `G-TBLK` title blocks with sheet revisions.
- `CT_CALC_CUP.xlsx`, `CT_CALC_ANNEX.xlsx`, `CT_CALC_LAB.xlsx` — 5-sheet calculation workbooks (`DesignPoint`, `OffDesign` with 180 Phoenix POR scenario bins summing to 8,760.0 hr/yr, `WaterBalance`, `Energy`, and `LifeCycleCost`) evaluated with the adopted EnergyPlus simulation basis (`YorkCalc`, `ChillerElectricEIR`, `Psychrometrics`, `SATURATED-EXIT` evaporation) and 2025 NIST Annual Supplement (`NISTIR 85-3273-40`) DOE/FEMP factors (`d = 3.0%`, 26-yr study period, 1-yr construction period).
- `constraint_register.csv` — 126 atomic requirement rows citing only adopted governing documents and clauses (zero superseded/cancelled/non-adopted authorities).
- `design_basis.md` — concise design basis documenting the weather basis (80.0 °F design WB, 81.0 °F redundancy WB, 41.0 °F 99.6% DB → no basin heater), declared `SATURATED-EXIT` evaporation method, the three required conflict resolutions, and the governing constraint lines per plant.

### Summary of Selected Optimal Designs

| Plant | Cells & Model | Material / Elim / Motor | Flow (gpm) | Reset Floor / Offset (°F) | COC (Max) | Peak kW / MCC (kW) | Annual Makeup / Alloc (kgal) | LCC (USD) | Net Savings (USD) | Governing Constraint (Margin) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| **CUP** | 4 × `CTX-0600-S` | `SS-304` / `DE-2` / 20 hp Prem (91.7%) | 1,800 | 65.5 / 11.5 | 4.14 (4.1421) | 515.07 / 528.00 | 9,564.4 / 10,300 | $5,645,535 | **$245,894** | `electrical capacity` (0.0245) |
| **ANNEX** | 4 × `CTX-0600-S` | `SS-304` / `DE-2` / 20 hp Prem (91.7%) | 1,800 | 79.5 / 11.4 | 4.00 (4.0009) | 570.37 / 590.00 | 12,587.4 / 12,600 | $7,638,964 | **$261,844** | `water allocation` (0.0010) |
| **LAB** | 3 × `CTX-0900-H` | `SS-304` / `DE-2` / 20 hp Prem (91.7%) | 2,025 | 57.5 / 9.0 | 3.87 (3.8794) | 635.17 / 641.14 | 16,904.8 / 17,400 | $7,769,304 | **$294,872** | `electrical capacity` (0.0093) |