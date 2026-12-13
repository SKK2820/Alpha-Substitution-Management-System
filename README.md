# Alpha Substitution Management System

# Owner - S Karthikeyan All Copyrights Reserved, Contact - s.karthikeyan2820@gmail.com
# Database All Copyrights Reserved By Alpha Groups Of Institutions

## Comprehensive Developer Handoff

**Last Updated:** 13 December 2026  
**Hours Spent:** ~403 Hours  
**Original Document Date:** 2 November 2025  
**Project:** Alpha Substitution Management System  
**Technology:** Python, Flask, TiDB Cloud (MySQL-compatible), HTML, CSS, Bootstrap  
**Hosting:** Render  
**Purpose:** Operational and developer handoff for maintenance, testing, deployment, and future development.

------------------------------------------------------------------------

# Alpha Substitution Management System

The Alpha Substitution Management System is a web-based application developed to simplify and organize the process of managing teacher absences and arranging classroom substitutions at Alpha School, CIT Nagar. It brings administrative activities into one platform, reducing the need for scattered records and manual coordination.

The system allows authorized users to maintain teacher profiles, class assignments and timetables. Absences can be recorded for dates, while previous and upcoming absence records can be searched, reviewed and managed. Based on the timetable and the selected absences, the application generates substitution requirements and identifies eligible teachers who may be available to handle them.

Candidate generation considers timetable availability and the system's assignment rules. The application also supports shared timetable arrangements, where two absent teachers may jointly handle the same class and period. Such requirements are grouped by class section and period, including the configured Maths–Biology, Computer Science–Biology and Computer Science–Maths combinations, as well as the applicable laboratory groupings. Each grouped substitution can be linked to multiple absence records, allowing the system to preserve the relationship between the requirement and every absent teacher involved.

The generated substitutions can be reviewed by the Vice Principal before finalization. The platform also provides teacher-specific dashboards, authentication, substitution records, reports and historical views so that staff can access information according to their role.

Absence management is designed to maintain accurate linked records: deleting one absence removes only its association with a shared substitution, while a substitution is cleaned up when no linked absences remain. The notification system provides feedback about important administrative actions, including absences recorded or deleted by another administrator, substitution reassignment, timetable or teacher capability changes, and unassigned substitution requirements after finalization.

Built with a Python Flask backend and a TiDB Cloud MySQL-compatible database, the system is deployed on Render and supports access through a web browser. Overall, Alpha Substitution Management System aims to make the school's substitution workflow more structured, traceable and efficient while keeping the substitution eligibility and assignment process consistent.

------------------------------------------------------------------------

# Recent Web Application Updates — December 2026

The web application has received several backend security, reliability and performance improvements while retaining its existing substitution workflow.

## 1. Authentication and Account Security

- Passwords are stored using secure password hashing rather than plaintext.
- Login and password-related operations are protected by server-side rate limiting.
- Login limits: 10 attempts per account/IP and 120 per IP within a 15-minute window.
- Password-related limits: 5 attempts per account/IP and 60 per IP within a 15-minute window.
- A bounded in-memory fallback is available when the database-backed rate limiter encounters an error.
- Unknown usernames undergo dummy password verification to reduce authentication timing differences.
- Passwords must contain at least 10 non-whitespace characters, and common/default passwords are rejected.
- Newly created teacher accounts receive randomly generated initial passwords.
- Password updates and account changes support session invalidation.
- Teacher deletion also removes the associated login account and revokes its sessions.
- Changes to the shared staff password invalidate previously verified web access when the staff area is accessed again.

## 2. Database and Performance Improvements

- Database connection pooling has been improved.
- Request-level connection monitoring helps ensure that unused connections are returned to the pool.
- Unfinished transactions are rolled back before connections are returned.
- Background notification workers use safer database connection and cursor cleanup.
- Request performance monitoring records database and request execution timings.

During performance testing, substitution generation for 15 teachers and 72 records completed in under 2 seconds. This is an observed test result, not a guaranteed execution time for every dataset.

## 3. Backend Maintenance and Reliability

- An automated maintenance endpoint supports scheduled server-side housekeeping.
- A scheduled job is configured through cron-job.org to call the internal maintenance endpoint every 10 minutes.
- The maintenance request is protected using a secret header configured through Render environment variables.
- Authentication rate-limit records are maintained through backend housekeeping.
- Database connection cleanup and notification worker lifecycle handling have been improved to reduce resource leaks and unnecessary database contention.

## 4. Session Management

A seven-day persistent web-session update has been prepared for the web application.

**Deployment status:** The seven-day session patch must be confirmed as deployed before this duration is considered active in production.

------------------------------------------------------------------------

# Core Substitution Workflow Preservation

The recent security, database and reliability improvements were made without intentionally changing the existing substitution business logic.

The following existing behaviour remains protected:

- Teacher eligibility and candidate generation.
- Timetable availability and clash detection.
- Candidate scoring and ranking.
- Shared timetable grouping and subject combinations.
- Linking multiple absence records to a grouped substitution.
- Absence deletion and linked substitution cleanup.
- Substitution review, assignment and finalization rules.

Any future change to these areas should be reviewed separately and tested carefully before deployment.

------------------------------------------------------------------------

# Future Development and Maintenance

Future development should prioritize reliability, maintainability, security and usability while preserving the established substitution workflow.
Before deploying backend changes, verify authentication, teacher and administrator workflows, absence management, substitution generation, review and finalization, notifications, reports and database operations.
Changes affecting shared substitution records or assignment behaviour should receive separate review and regression testing before being released.


**Developed for Alpha School, CIT Nagar.**

*Your School. Your Schedule. Your Staff Portal.*

© 2026 SKK All Rights Reserved.
