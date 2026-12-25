# ChurchMap compact search comparison

The screenshots use San Mateo, CA and a fresh signed-out Edge profile. Before is the live redesign, old is the parent of 1d403a6f, and after is the compact layout at c1c8c24. All browser dimensions in the report are CSS pixels. The 937px viewport uses a device scale factor of 1.5.

| Viewport | Live redesign first card y | Old first card y | Updated first card y | Map before | Map old | Map after |
| --- | ---: | ---: | ---: | --- | --- | --- |
| 390 × 844 | 704 | 612 | 328 | List first | List first | List first |
| 937 × 700 | 1186 | 446 | 200 | 375 × 490 | 517 × 407 | 517 × 531 |
| 1405 × 900 | 1183 | 446 | 200 | 562 × 630 | 985 × 607 | 985 × 731 |

- [390 before](before-390.png), [390 old](old-390.png), [390 after](after-390.png)
- [937 before](before-937.png), [937 old](old-937.png), [937 after](after-937.png)
- [1405 before](before-1405.png), [1405 old](old-1405.png), [1405 after](after-1405.png)

At 937×700 the first two San Mateo cards end at y=449 and y=656, and the third starts at y=657. At 1405×900 the first three end at y=449, 656 and 863. Result church names measure 18px, body text 14px and compact evidence labels 11px. The map starts at y=169 on desktop and reaches the viewport bottom. Only the result list scrolls.

The old version and the redesigned version both presented one 20-listing cluster for San Mateo at the initial radius. The updated map still fits the current search radius. It has a finer zoom step and an explicit Zoom to loaded churches control that opened four individual pins and four smaller clusters at 937px. Pescadero displayed separate pins at the initial radius. Plotting the full radius still combines overlapping pins in dense parts of San Mateo and Brooklyn.

Playwright covered San Mateo, Brooklyn, and Pescadero at 390×844, 937×700, 1280×800, 1405×900, and 1920×1000. The 15 final search checks had no horizontal overflow or application console errors. The signed-in layout was simulated with a local fixture and its landing search ended at y=461 at 937×700. Opening a church, browser Back and Forward preserved the results address and restored the tested 210px scroll position. The phone Map/List controls were exercised. Profile, Status, methodology and the sign-in dialog were checked separately. Public listing reads were live, and the local browser harness supplied cached profile details for POST requests.
