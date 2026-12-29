- **The Analysis Catalog shows clearer labels for 161 legacy studies, and the ancestry mixture of 338 studies
  labelled European (#696, #698).** `ieu-a-69`, one of six Shungin studies all called "Waist circumference",
  now reads "Waist circumference (females, adjusted for BMI)". Three columns are new: `label_source`
  (`analyses.tsv` or `description_table`), `ancestry_groups`, and `assigned_ancestry_share`, the share of
  participants recorded as the Assigned Ancestry, blank for the five studies whose source does not say. The
  values come from two reviewed tables in `resources/annotations/descriptions/`; no Store or bundle changes.
  A row that no longer fits its Analysis refuses the Catalog build, and the served version stays.
