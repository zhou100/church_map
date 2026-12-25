# Search and map polish

Signed-out Playwright screenshots using live read-only search data. Dimensions are CSS pixels. The 937 × 700 run used device scale factor 1.5.

- Tested 390 × 844, 937 × 700, 1280 × 800, 1405 × 900 and 1920 × 1000 with San Mateo, Brooklyn and Pescadero. No horizontal overflow or browser console errors in the tested paths.
- The results pane kept the same measured box with preferences open and closed. Escape, outside click and the trigger closed the panel. Escape and trigger dismissal returned focus to the trigger.
- At 390 px the header and search controls scrolled out of view, with List / Map still reachable. The map canvas was 754 CSS pixels tall. Back restored the list to 520 CSS pixels of scroll, Forward reopened the profile, and scrolling to the bottom loaded the next page.
- On the first San Mateo map, 937 px showed four separate pins and clusters of 3, 3, 6 and 4. At 1280 px there were nine separate pins and five small clusters. At 1405 and 1920 px there were eleven separate pins and four small clusters. The map retained its viewport when loading more results and hovering a card after using the whole-area control.
- Also inspected the landing, How it works, Status, Privacy and profile at 390, 937 and 1280 px. Status screenshots may show its loading message while the analytics request is pending.
