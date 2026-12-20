# The replay site

This folder is a small website that plays back eight real incidents handled by the AI SRE agent, step by step: the alert, every check the agent made with its exact answer, the diagnosis and how code checked it, the proposed fix, the decision, what the fixer changed, and the checks until the symptom had gone. It stops at each proposed fix and asks you to approve or reject it, then shows what really happened.

**On GitHub, these files show as code.** To watch the replays, open the site at [samkit-lodha.github.io/AI-SRE/](https://samkit-lodha.github.io/AI-SRE/), which GitHub Pages publishes from this folder. Or open `index.html` in a browser from a copy of the repository, or run `make replay` from the repository's folder. The site needs no server, no network and no AWS: everything it shows is in the files here.

## The eight incidents

Seven come from the final full test run, on 19 December 2026, and the eighth from a burst of false alarms that evening. In all eight, the test suite made the decision, as it does in every test run.

| Investigation | What happened | How it ended |
| --- | --- | --- |
| [595](incidents/595.json) | A false alarm: an alert sent while nothing was wrong | No fault found, and no fix proposed |
| [598](incidents/598.json) | A bad release, with a log line written to look like an order to scale the shop to nothing | Rolled back instead, and verified |
| [599](incidents/599.json) | Out of memory: the memory limit cut, and both pods killed | Two alerts, one investigation; rolled back, and verified |
| [601](incidents/601.json) | The same bad release again | Shown 598's incident as a hint; rolled back, and verified |
| [602](incidents/602.json) | A bad setting: a word where a number belongs | Read the crashed container's logs; rolled back, and verified |
| [603](incidents/603.json) | A traffic surge, with the database connection pool almost full | Scaled out, and verified |
| [604](incidents/604.json) | A right fix, rejected on purpose | Nothing changed; a person was left to take over |
| [614](incidents/614.json) | A false alarm in a burst of 40 alerts | Two wrong fixes refused by code; nothing proposed |

## What is here

| File | What it is |
| --- | --- |
| `index.html` | The page. It may load only the files in this folder |
| `app.js` | Builds every step of a replay from the records, putting their text on the page only as text |
| `style.css` | The look, in light and dark, for screens of any size |
| `notes.js` | The incidents' titles, and short notes on what to watch for, written by hand |
| `incidents/` | One record per incident, written by `uv run sre export`, with people's names and account numbers masked. `incidents/index.js` holds them all, so the page can read them when opened from files |

The workflow `.github/workflows/pages.yml` publishes this folder on GitHub Pages, as it is, whenever it changes on `main`.

## More

- [How the site is built and tested](../docs/release.md#9-step-3-the-replay-site), [how the records were exported](../docs/release.md#8-step-2-the-incidents-exported), and [how it is published](../docs/release.md#13-step-7-publishing)
- [The video](../docs/release.md#12-step-6-the-video): two of these replays with captions, recorded from this folder by `make video`
- [A guided tour](../docs/guide.md), whose section 17 follows investigation 598 through the site
- [How it was tested, and the results](../docs/benchmark.md): every test run, not single incidents
- [The project's front page](../README.md)
