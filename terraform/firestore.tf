# One (default) Firestore database in Native mode. The free tier applies to the
# (default) database. Its location cannot be changed after creation.
#
# Collections are created by the first write, not by Terraform:
#   roster        boats: boat_name, sail_number, hull_color, sail_color, loa_ft,
#                 multihull, phrf, furling_credit_eligible. Division and TCF are computed.
#   series        one per series: kind (summer or winter), name, start and end dates
#   races         one per race date: series, per-division start times, cutoff,
#                 entry list, status. Created on the first clip or command for the date.
#   race_results  one doc per detected crossing: clip link (gs:// URI), finish time,
#                 elapsed and corrected seconds, credits, status (SCORED, PENDING_ID,
#                 AFTER_CUTOFF, NO_RACE) and flags. Live, and rescored on every new clip.
#   finals        one frozen snapshot per finalized race. Standings and stats use these.
#   clips         processing ledger that stops retries and duplicate events from
#                 re-running Gemini
resource "google_firestore_database" "default" {
  name        = "(default)"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  delete_protection_state = var.firestore_delete_protection ? "DELETE_PROTECTION_ENABLED" : "DELETE_PROTECTION_DISABLED"

  depends_on = [google_project_service.apis]
}
