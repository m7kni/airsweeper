---
description: Check gaps in searchable text and try a local simulation of search by meaning.
kind: guide
reader: user
---

# Search coverage and meaning

Choose **Search coverage** on the search page. The table groups items by UTC date and field. Compare **Possible** with **Searchable** before treating an empty result as evidence. A call may have no speech, for example. When at least a fifth of messages and calls in the period lack text, an empty word search warns you.

A gap is not always a queue. **Waiting** means the index or speech model still has work to do. **Failed** counts attempts that did not work. The last update is the most recent one in that group. Word counts cover items eligible for the word index. Edit counts cover items with that edit. Speech rows separate the automatic readings by model.

On a large copy the viewer worker counts each recording alongside the word index. After an upgrade, run `airsweeper viewer migrate` with your viewer configuration and start the worker as in the [deployment guide](deploy.md). The first pass reads the existing recordings. Later passes replace counts for new or changed recordings. The page shows the age of the oldest count. While the worker catches up, the table is partial and estimates and gap totals wait. Choose **Refresh coverage** to check again.

Edits and names are read when you open the page. A new speech reading can take two worker passes to appear as searchable: one to find the reading and another to see the word index catch up. The separate listener index has its own count time. Neither count sends text. The viewer checks the original passages again before using an estimate.

## Try meaning search

This is a local simulation, off by default. It groups a few related words, so a search for *car* can find *vehicle*. It does not contact a provider, use the listener's index or spend money. Editing must be set up to reserve an allowance.

1. Choose the allowed types and a daily word limit. Only messages that passed their check qualify. Automatic transcripts are a separate choice. Both must pass a conservative prose check. Encrypted items and items with positions never qualify.
2. Enable meaning search and choose **Save and estimate**. This sends nothing. Check the number of distinct passages and the estimate for the next batch. The simulated rate is one penny per hundred words.
3. Choose **Send batch for indexing**. Repeat for more batches. Identical text needs indexing only once. The coverage table counts eligible passages, including separate readings of one call.
4. In **Search**, choose **Meaning**. Check the words in the preview. **Send words and search** also sends those typed words to the stand-in. The other filters stay with the viewer. A link alone never sends a query to the stand-in.

The newest 50 matching passages are shown as likely matches. Choose one to open the item. Choose **Exact** to keep the filters but require the words themselves. Exact and fuzzy searches do not need the stand-in or its allowance.

The viewer reserves the whole charge before each request. A failure or restart does not return it, even when no result arrived. Indexing and typed queries share one allowance per UTC day. Switching off stops new requests. Rebuilding the viewer's derived tables clears the entire simulation, including its settings and reservations, and switches it off.
