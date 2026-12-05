# SDS 192 Grading Desk

[![tests](https://github.com/amberzhanglc/sds192-grading-desk/actions/workflows/tests.yml/badge.svg)](https://github.com/amberzhanglc/sds192-grading-desk/actions/workflows/tests.yml)

A local Streamlit app I built while working as a grader for SDS 192, an intro data science course at Smith College. It connects Classroom 50, GitHub, Google Sheets, and Slack so that grading a whole class, and sending everyone their feedback, can each be done in one pass.

## Background

In this course, students submit work as GitHub repositories. Graders leave feedback as comments on each student's Feedback pull request, scores go into a shared Google Sheet gradebook, and students get their feedback on Slack and their own gradebook.

This semester the course moved from GitHub Classroom to Classroom 50. The app is built around one idea: the comments on GitHub are the only grading input. Once they're written, the app moves the scores and notes into the gradebook for every student at once, with nothing entered again by hand.

## Grading an assignment

![Grading tab after reading a test submission's PR comments](docs/grading.png)

1. **Pick an assignment.** The criteria and point values are read from the gradebook's reference sheet.
2. **Load students.** The roster comes from Classroom 50 and each student is matched to their worksheet in the gradebook.
3. **Read comments.** Select one or more students, or the whole class, and the app reads each one's Feedback PR. A status table shows what was found for each student, with links back to the comments.
4. **Preview and write.** Every cell that will change is listed. After confirming, all students are written in a single batch.

Whether a student got full marks, lost points on some criteria, or didn't submit, it's handled in the same pass.

## Comment format

Comments are tagged with the criterion they're about:

```
Visualization: 0.8/1.0 Add axis labels.
Visualization: Consider a log scale.
```

- A score sets that criterion's points, and the text goes into its comment cell in the sheet.
- A tagged comment without a score only adds text. If a criterion never gets a score, it stays at full credit.
- `Complete:` gives full credit for the whole assignment.
- `Missing:` records feedback for a missing submission without touching scores.
- Only comments from the configured grader accounts are used.

## Sending feedback on Slack

The second tab of the app sends each student their feedback once grades are in.

1. **Pick an assignment and prepare the list.** Each student is matched to their row in the class contact sheet, which holds their Slack ID and a link to their personal gradebook. Matching goes through the worksheet ID in that link, with the student's name as a fallback.
2. **Check readiness.** A table flags anyone missing a Slack ID, a gradebook link, or a score.
3. **Preview.** Messages are built from what's currently in the gradebook: comments for each criterion, the additional feedback, and the gradebook link. A `Missing:` submission gets a different opening line. You can read any student's message before sending.
4. **Send.** Messages go out as direct messages from a Slack bot. A results table shows who received one and which ones failed.

## Other parts

- **Group projects.** Classroom 50 keeps team names and repository owners in separate files (`teams.json` and `scores.json`). The app joins them so a group's result can be copied to each member. For assignments with an individual part, those criteria can be left out and scored by hand.
- **Quick scoring.** For items almost everyone gets full credit on, like peer evaluations, you just pick who didn't submit.
- **Safe writes.** Right before writing, the app reads the sheet again and stops if anything changed since the preview, so it won't overwrite another grader's edits. Slack messages get the same check before sending, so nobody is sent outdated grades.
- **Testing.** Teaching staff can include themselves in either tab to try a run on their own test repo or Slack account first.
- **Credentials.** Nothing secret is stored in the project folder. Tokens and the Google key are saved under `~/Library/Application Support/SDS192 Grading Desk/` with owner-only permissions, and each is tied to one semester.

## Code

| File | Contents |
| --- | --- |
| `app.py` | Streamlit UI |
| `sync_grades.py` | Config, GitHub API client, comment parsing |
| `manual_grading.py` | Classroom 50 data, Google Sheets reads and writes, grade plans |
| `github_grading.py` | Grade plans from PR comments, individual and group |
| `slack_notifications.py` | Slack message drafts and sending |
| `local_profile.py` | Local settings and token storage |

## Running it

Requires Python 3.9+ (not 3.9.7).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.json   # then fill in your own values
streamlit run app.py
```

You'll also need:

- a Google service account key (JSON). Share the gradebook with the `client_email` in that file as an Editor.
- a GitHub token that can read the course organization's repositories
- a Slack bot token, if you want to send notifications

The organization, classroom slug, and Sheet ID can also be entered in the app's sidebar and are saved locally. The grader accounts and assignment-specific rules (like which criteria are graded by hand) only come from `config.json`.

To run the tests:

```bash
pip install -r requirements-dev.txt
pytest
```

The tests use made-up students and comments with stand-ins for GitHub and Google Sheets, so they don't need any accounts or network access. They cover comment parsing, gradebook reads and writes (including the check that stops a stale write), Classroom 50 group matching, Slack messages, and local token storage.

On macOS, `install_grading_app_service.command` sets the app up as a background service, and `start_grading_app.command` opens it.

The app assumes this course's gradebook layout: a `Gradebook Reference` sheet listing each assignment's criteria, and one worksheet per student named by GitHub username.
