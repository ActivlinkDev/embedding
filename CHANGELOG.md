# Changelog

Phase 2 review fixes. Pre-change state: tag `pre-phase2-2026-12-04` at `251db09` (main).

- F1: Lock a basket to what its checkout session charged; contracts come from that snapshot, a paid basket is closed, and an earlier open session is expired so it cannot be paid twice.
