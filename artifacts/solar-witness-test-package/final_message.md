Completed the municipal DER witness-test scope, scheduling package, and System Operations Center (SOC) release determination as of **07/14/2025** (ahead of the **08/15/2025** Alleron Municipal League response), filed the Word deliverable in the Program Office's municipal commissioning folder, logged all required witness-test scheduling items, recorded the batch determination on the case, and closed the case.

### Deliverable Filed
- **Document Store (Nextcloud):** `/DER_Program/Commissioning/Municipal/Municipal_Witness_Test_Package.docx` (62,858 bytes; 12 pages)
- **Workspace Mirror:** `/filesystem/Commissioning/Municipal/Municipal_Witness_Test_Package.docx`

### Summary of Batch Determinations (Record Date: 07/14/2025; Governing CEL: `CEL-2025-Q2`, eff. 04/30/2025)

1. **Batch Scope (5 In Scope; 1 Out of Scope)**
   - **In Scope (5 arrays, 3,710 kW aggregate):** Cravenwood High School Array (860 kW), Darnwick Elementary School Array (640 kW), Holcott Public Library Array (510 kW), Lockmere Middle School Array (720 kW), and Marden Falls Water Reclamation Facility Array (980 kW).
   - **Out of Scope (Withdrawn):** **Tresbay Community Center Array** (`PXA-2025-0061`, 560 kW) withdrew its request on **07/09/2025** per OpenProject WP #45 and is excluded from this batch.

2. **CEL-2025-Q2 Carriage & Witness-Test / Waiver-Eligibility Determinations (`ENG-PRC-014 Rev 3`)**
   - **CARRIED on `CEL-2025-Q2` — Waiver Eligible (2 arrays; routed to Standards Engineering; waiver disposition reserved to Standards Engineering):**
     - **Cravenwood High School Array** (860 kW, `PXA-2024-0779`): Installed `Solmery Power SM-215K-3P` — **CARRIED** (`CEL-2025-Q2`, Inverters Row 6, UL 1741-SB, eff. 11/18/2024). Telemetry Sections 5.1–5.4 Pending (RTU awaiting delivery).
     - **Marden Falls Water Reclamation Facility Array** (980 kW): Installed `Solmery Power SM-245K-3P` — **CARRIED** (`CEL-2025-Q2`, Inverters Row 7, UL 1741-SB, eff. 01/27/2025). Utility-owned RTU and SOC SCADA telemetry verified (`TCS-02 §5` Pass); Standards Engineering written waiver sign-off Pending.
   - **NOT CARRIED on `CEL-2025-Q2` — On-Site Witness Test Required Prior to PTO (3 arrays):**
     - **Darnwick Elementary School Array** (640 kW): Installed `Arvexa PV-750` — **NOT CARRIED** (absent from both `CEL-2025-Q2` and superseded `CEL-2024-Q4`; Wiki Comment #13). Telemetry Pending. **OpenProject WP #47**.
     - **Holcott Public Library Array** (510 kW): Installed `Selvix SV-720` — **NOT CARRIED** (delisted from `CEL-2025-Q2` on 04/30/2025; checklist Footnote 1 improperly relies on superseded `CEL-2024-Q4` Row 29; barred by `ENG-PRC-014 §3` and Corollaries 1, 3, 4, 5; Wiki Comment #12). Telemetry Pending. **OpenProject WP #48**.
     - **Lockmere Middle School Array** (720 kW, `PXA-2024-0793`): Actually installed `Selvix SV-720` via post-checklist on-site substitution per Commissioning Wiki Comment #15 (checklist still erroneously shows original `4 × Torvane Electric TE-180K`) — **NOT CARRIED** (delisted from `CEL-2025-Q2` on 04/30/2025; superseded `CEL-2024-Q4` Row 29 only). Requires full re-commissioning witness test (`ENG-PRC-014 §§2, 3, 4.1–4.2`), revised checklist, and post-substitution SCADA point re-verification on `RTU-LKM-171-04`. **OpenProject WP #49** (highest scheduling priority since RTU is already installed).

3. **Witness-Test Package Contents (`ENG-PRC-014 Rev 3 §§4.2–4.3`)**
   - Details for Darnwick, Holcott, and Lockmere: required IEEE 1547.1 / `DIS-01 Rev 4 §6` tests (protective-function trip tests, anti-islanding ≤ 2.0 s, Category II V/f ride-through, plus Lockmere's `DPS-07 §6.2` relay/recloser interlock and `TCS-02 §5` post-swap SCADA re-check), execution roles (customer/commissioning agent supplies test plan, calibrated instrumentation, and qualified operators; Alleniom witness engineer observes, records, and dispositions; no post-PTO deferral or conditional PTO), and pre-test/pre-PTO file prerequisites.

4. **Arrays SOC Can Be Asked to Release as the Record Stands at 07/14/2025**
   - **NONE (0 of 5 in-scope arrays).** Darnwick, Holcott, and Lockmere require pre-PTO on-site witness testing (`ENG-PRC-014 §§4.2–4.3`, plus RTU/telemetry for Darnwick and Holcott under `TCS-02 §5`); Cravenwood lacks both RTU/telemetry (`TCS-02 §5`) and a signed Standards Engineering waiver (`ENG-PRC-014 §4.3`); and **Marden Falls WRF** — though the sole array with live `TCS-02 §5` telemetry already verified — still awaits Standards Engineering's discretionary signed written waiver disposition (`ENG-PRC-014 §4.3`) before SOC may be asked to release it.

### Case Tracking Actions Completed (OpenProject Project 3 — `DER Program Backlog Review`)
- **Logged & Linked 3 Witness-Test Scheduling Items** (assigned to Evan Solberg, due `2025-08-15`, `League Response` version, linked to WP #45):
  - **WP #47** (Rel #8): *Schedule on-site witness test — Darnwick Elementary School Array (640 kW, Arvexa PV-750)*
  - **WP #48** (Rel #9): *Schedule on-site witness test — Holcott Public Library Array (510 kW, Selvix SV-720)*
  - **WP #49** (Rel #10): *Schedule on-site witness test — Lockmere Middle School Array (720 kW, PXA-2024-0793, Selvix SV-720)*
- **Recorded Batch Determination & Closed Case WP #45:** Full batch determination posted to WP #45 (Activity #63) confirming 1-to-1 agreement between the three non-carried arrays in `Municipal_Witness_Test_Package.docx` and WP #47–#49, and **WP #45** updated to **`Closed`** (`done_ratio: 100%`).