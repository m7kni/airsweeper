---
description: Check gaps in searchable text, control spending and find messages and calls by meaning.
kind: guide
reader: user
---

# Search coverage and meaning

Choose **Search coverage** on the Search page. The main coverage tables group items by UTC date and field. Compare **Possible** with **Searchable** before treating an empty result as evidence. A call may have no speech, for example. When at least a fifth of messages and calls in the period lack text, an empty word search warns you.

A gap is not always a queue. **Waiting** means the index or speech model still has work to do. **Failed** counts attempts that did not work. The last update is the most recent one in that group. Word counts cover items eligible for the word index. Edit counts cover items with that edit. Speech rows separate the automatic readings by model.

On a large copy the [viewer worker](setup.md#start-the-background-worker) counts each recording alongside the word index. The first pass reads the existing recordings. When the rules for eligible text change, the worker checks stored messages and transcripts again. This check does not send text or replace saved vectors. Later passes replace counts for new or changed recordings. The page shows the age of the oldest count. While the worker catches up, the table is partial and estimates and gap totals wait. Choose **Refresh coverage** to check again.

Edits and names are read when you open the page. A new speech reading can take two worker passes to appear as searchable: one to find the reading and another to see the word index catch up. These counts send no text. The viewer checks the original passages again before using an estimate.

Under **Searchable text by recording hour**, choose a date and **Show hours**. This date and its hour labels use the header time zone. Each hour links to Search for messages and calls in that exact interval, including both ready and unready items. Repeated hours when the clocks go back have separate links.

## Review transcripts

**Speech transcription** in **Search coverage** and under **Recordings and jobs** > **Operations** counts shared queue work by model, not calls with searchable words. **Done** and **No speech** both count as completed work. Choose a non-zero state count to open its matching calls. These links are useful for finding failures or waiting work without relying on the word index.

In **Calls**, open **Transcript status / confidence** and choose a model and, if needed, a state. To review low scores, copy the exact model version shown beside a **Transcript score**, enter **Score below**, and choose **Apply speech filter**. Only finished readings with a reported score strictly below the threshold from that model and version match. Transcript scores and segment confidence use the model's own scale. They are not probabilities or counts of searchable words, and cannot be compared across models. Listen before using them to judge the words.

Worklists use **Newest** and can be narrowed with call filters such as time and channel. They cannot be combined with word searches, **Has transcript** or saved structured searches, or saved as searches or alerts. A conversation card lists and plays only matching calls in the worklist. Opening a call shows its full conversation separately.

The [background worker](setup.md#start-the-background-worker) recounts the archive on a timer. **Counted at** shows the last complete count, which stays available if a recount fails. Calls that have changed since then can be left out of the list. If a new count replaces the list while you are paging, reopen it from the totals.

On a large copy, archive totals and their links are available after the first complete recount. Additional call filters, conversation cards and score thresholds still need a small copy for a live worklist. If the viewer cannot read the shared queue, it does not show partial totals. Ordinary call and word searches are unchanged.

## Check the shared vector index

Coverage checks the text actually used by Meaning, not the whole stored document. For example, a joined transcript includes headings that the embedding sender does not send. A **Matched** vector belongs to a current eligible passage and has the right dimensions for its stored model. **Incompatible** vectors share a passage hash but have the wrong dimensions or an unregistered model. **Passage coverage** counts distinct messages and transcript passages using any compatible model, not just the selected Meaning model.

**Orphaned** vectors have no current eligible passage. Cached queries and vectors of replaced text are kept; their presence is not a fault. Coverage warns when current passages lack compatible vectors or when meaning indexing is off and eligible passages are waiting. A passage sample cannot determine which vectors are orphaned, so that total is omitted.

On large copies, **Whole index as of** shows when the viewer worker counted the archive. The worker recounts on a timer. **Refresh coverage** reads the latest complete result; it does not start a recount. If a recount cannot finish, the previous result and its age stay visible. Before the first whole-index count, the page labels any numbers that come from checking only a sample.

## Set up meaning search

Meaning search is off by default. Exact and fuzzy searches work without it. Use a private viewer. Anyone who can open an editable viewer can change these settings and spend the allowance.

1. Install the `search` extra. Give the viewer and the listener the same private JSON settings file, readable only by their account. Replace the example address with the base URL of your OpenAI-compatible gateway. The sender appends `/embeddings`. For the paid model below, preload the `cl100k_base` tokenizer for both processes. The gateway supplies the key.

    ```json
    {
      "viewer": true,
      "address": "http://localhost:8080/v1",
      "model": "text-embedding-3-large",
      "dimensions": 1024,
      "price_per_million": "0.13",
      "tokens_per_day": 1000000
    }
    ```

    To keep text on this computer, use a model server that runs offline and set `address` to its numeric loopback URL, for example `http://127.0.0.1:8080/v1`. A private IPv4 or unique local IPv6 address also works but sends text across the network. Check that the server does not forward requests.

    Set `price_per_million` to `0`, `model` to your local model name and `dimensions` to `512`, `768` or `1024`. The name above is reserved for paid use. Give different models distinct names: the cache uses the name and dimensions together. Changing either local setting requires fresh permission. Omit `encoding`. Local requests need no tokenizer download and count one unit per UTF-8 byte towards the shared daily token limit. The dollar limit does not apply.

2. Stop old embedding jobs. Upgrade the search copy as its owner. This command sends nothing. On an existing copy it adds the missing indexes for 512 and 768 dimensions. Allow time for the database to read the stored vectors.

    ```sh
    airsweeper listen embed --dsn-file writer.dsn --settings embedding.json --prepare
    ```

3. In addition to the [viewer roles](deploy.md), give the edit role the following rights. Both viewer roles need to read the new tables.

    ```sql
    GRANT SELECT ON radio.embedding_control, radio.embedding_send TO viewer_read, viewer_edit;
    GRANT INSERT ON radio.embedding_model, radio.embedding, radio.embedding_send TO viewer_edit;
    GRANT INSERT, UPDATE(tokens, dollars) ON radio.budget TO viewer_edit;
    GRANT UPDATE ON radio.embedding_control TO viewer_edit;
    ```

4. Set `embedding_file = "embedding.json"` under `[viewer]`, beside `read_dsn_file` and `edit_dsn_file`. The path starts at the folder of the viewer configuration. Check that the [viewer tables are current](edits-and-backup.md#set-it-up), then restart the viewer and its worker. Let the worker recount the recordings. Earlier simulation settings give no permission to send.

## Choose what to send

On **Search coverage**, choose the allowed radio types and whether to include automatic transcripts. Set a daily token limit, tick **Enable meaning search and sending typed words** and choose **Save and estimate**. Saving sends nothing. A change of gateway needs a new opt-in.

* Checked, clear messages need four words of at least two letters, including a common English word or request. Numbers and codes may occur in the sentence. The sender skips test pages and heartbeats.
* You can choose any voice type that the viewer can play. Calls lasting 60 milliseconds or less are excluded. Completed call transcripts need three words. Numbers, times and call signs count. If a digital call's privacy is unknown, each sentence needs three distinct words from a small English vocabulary, including a verb. Those words must cover at least half the sentence. The limit is 24 words per sentence. Recognition loops fail the check.

The sender excludes encrypted or protected items and position reports. It checks for coordinates, grids, links and email addresses. It sends no recordings or item metadata. The checks can miss private details. **Names, addresses, phone numbers and health information can appear in the text.** Use a gateway approved for that content.

Choose **Send batch for indexing** after checking the estimate. To fill the archive from the command line, use the same file and the same database. Run the first command for a local estimate and the second to send.

```sh
airsweeper listen embed --dsn-file writer.dsn --settings embedding.json
airsweeper listen embed --dsn-file writer.dsn --settings embedding.json --execute
```

In **Search**, select **Meaning**, type your words and choose **Search**. This sends new search words straight away. Letters, digits, hyphens and apostrophes are allowed, including codes such as `FL350` and `10-4`. Filters stay local. Opening a link or changing a filter can reuse a saved vector. It never sends words to the gateway.

Meaning combines word matches with similar meanings. A matching code can come before a paraphrase even if the model missed the code. Only texts with a vector qualify. API clients can set `hybrid` to `false` to use vectors alone.

Each distinct text appears once, best match first among the texts found. The first page can use an approximate index, so it can miss some close matches. The most recent hearing breaks a tie. Open the text to see each message or call, newest first. The count, times and channels reflect your filters. Two identical transcripts of the same call count as one hearing.

Choose **More** to see the next texts without sending your words again. The viewer remembers which texts it has shown, so losing a hearing does not hide the next page or repeat an earlier result. Start again to include new recordings. If the viewer restarts or forgets an old list, it asks you to start again. Narrow searches that exceed 100,000 distinct results.

A warning means the results are partial. Check coverage before treating an empty result as evidence.

## Control spending

At the rate above, a million tokens a day allows up to $0.13 per UTC day. The total limit is $10 across all days. **Turn off meaning search** stops new requests from the viewer and the shared listener. A request already reserved can finish.

Identical text shares one vector. The database commits the hash, token count and cost before each request. A failed or interrupted send keeps its charge and has no automatic retry. The displayed total includes those reservations.

If the gateway rejects your search words with HTTP 429 or 503, wait until it is available and choose **Search** again. Each attempt counts towards both limits. If the reply was lost, the viewer cannot tell whether the request succeeded and will not send those words again. This also applies to older reservations without a recorded rejection.

The viewer rebuilds its own tables without touching the allowance. Preserve `radio.budget`, `radio.embedding_control`, `radio.embedding_send`, `radio.embedding_model` and `radio.embedding` together if you rebuild the search copy.
