# One (default) Firestore database in Native mode. The free tier applies to the
# (default) database. Its location cannot be changed after creation.
#
# Collections are created by the first write, not by Terraform:
#   roster        boats: boat_name, sail_number, hull_color, sail_color, division,
#                 phrf, furling_credit_eligible (TCF is computed from phrf and rules.json)
#   races         one doc per date (id YYYY-MM-DD) holding race_start
#   race_results  one doc per detected crossing: clip link (gs:// URI), finish time,
#                 elapsed and corrected seconds, credits, status (SCORED, PENDING_ID,
#                 NO_RACE_START) and flags
#   clips         processing ledger that stops retries and duplicate events from
#                 re-running Gemini
resource "google_firestore_database" "default" {
  name        = "(default)"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  delete_protection_state = var.firestore_delete_protection ? "DELETE_PROTECTION_ENABLED" : "DELETE_PROTECTION_DISABLED"

  depends_on = [google_project_service.apis]
}
