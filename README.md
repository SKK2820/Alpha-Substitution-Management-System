# Alpha Substitution Management System

# Owner - S Karthikeyan All Copyrights Reserved , Contact - s.karthikeyan2820@gmail.com
# Database All Copyrights Reserved By Alpha Groups Of Institutions

## Comprehensive Developer Handoff
**Last Updated** 27 November 2026\
**Hours Spent:** ~ 320 Hours\
**Document date:** 1 July 2026\
**Project:** Alpha Substitution Management System\
**Technology:** Python, Flask, Oracle MySQL, HTML, CSS, Bootstrap\
**Purpose:** Operational and developer handoff for maintenance, testing,
deployment, and future development.

------------------------------------------------------------------------

# Alpha Substitution Management System

The Alpha Substitution Management System is a web-based application developed to simplify and organize the process of managing teacher absences and arranging classroom substitutions at Alpha School, CIT Nagar. It brings administrative activities into one platform, reducing the need for scattered records and manual coordination.

The system allows authorized users to maintain teacher profiles, class assignments and timetables. Absences can be recorded for dates, while previous and upcoming absence records can be searched, reviewed and managed. Based on the timetable and the selected absences, the application generates substitution requirements and identifies eligible teachers who may be available to handle them.

Candidate generation considers timetable availability and the system's assignment rules. The application also supports shared timetable arrangements, where two absent teachers may jointly handle the same class and period. Such requirements are grouped by class section and period, including the configured Maths–Biology, Computer Science–Biology and Computer Science–Maths combinations, as well as the applicable laboratory groupings. Each grouped substitution can be linked to multiple absence records, allowing the system to preserve the relationship between the requirement and every absent teacher involved.

The generated substitutions can be reviewed by the Vice Principal before finalization. The platform also provides teacher-specific dashboards, authentication, substitution records, reports and historical views so that staff can access information according to their role.

Absence management is designed to maintain accurate linked records: deleting one absence removes only its association with a shared substitution, while a substitution is cleaned up when no linked absences remain. Notifications provide feedback after actions.

Built with a Python Flask backend and a MySQL-compatible database, the system is deployed to support access through a web browser for staff. Overall, Alpha Substitution Management System aims to make the school's substitution workflow more structured, traceable and efficient while keeping the substitution eligibility and assignment process consistent.
