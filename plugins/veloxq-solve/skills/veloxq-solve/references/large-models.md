# Large models

Uploading a model above the inline limit of step 2, reading the result of
such a job, and sending its summary to the `report` tool, all with
`scripts/large_model.py` in the skill's directory. The steps named here are
the steps of SKILL.md.

The script runs on the user's machine in Claude Code and in code
execution on claude.ai. The server reads no result file above 256 MB and no model file at all, so
every job submitted by `file_id` is read with this script, whatever its
size.

1. Call `session_token`. It returns `access_token`, valid until
   `expires_at` (about an hour; call it again for a fresh one), and
   `api_url`, the API the token belongs to. Pass both to the script through
   the environment, the token as `VELOXQ_TOKEN` and the URL as
   `VELOXQ_API_URL`. Never write the token into the answer to the user,
   into `problem.json` or into any other file.
2. Write the model from a script, never by typing it. Up to about a million
   couplings write `problem.json` in the spec format of step 2
   (`json.dump`). Above that write `problem.npz` with numpy, which holds
   the same content as arrays and loads much faster:

   ```python
   np.savez("problem.npz", type="ising", i=rows, j=cols, value=couplings, linear=fields)
   ```

   `i`, `j` and `value` are vectors of one length with one quadratic entry
   each, and `linear` is the vector of linear terms. They mean what
   `quadratic` and `linear` mean in the spec. A user-supplied HDF5 file in
   the platform's native layout (group `Ising` with `biases` and
   `couplings`) is used as it is. Any other file is read in the script
   (h5py, numpy) and written out as a spec or as arrays. Never guess what
   an unlabeled matrix means: ask the user about sign conventions and index
   base when the file does not make them clear, since a wrong convention
   returns confidently wrong answers.
3. Upload it. With uv the script installs the veloxq-sdk package itself:

   ```bash
   VELOXQ_TOKEN=... VELOXQ_API_URL=... uv run <skill dir>/scripts/large_model.py upload problem.json
   ```

   Without uv, `pip install veloxq-sdk` and run the script with `python3`.
   It prints one JSON line with `file_id` and the model's `type`,
   `num_variables` and `num_interactions`. Initial states go into the
   upload with `--initial-states states.json`, a JSON list of states as for
   `initial_states` in step 2, a `.npy` matrix with one state per row, or
   the `result.json` of an earlier job, whose `top` samples become the
   states. A file uploaded without them cannot get them later, so
   `submit_job` refuses `initial_states` with a `file_id`. An HDF5 file is
   uploaded as it is, without states.
4. `submit_job` with `file_id` set to the printed id and `wait_seconds` 30,
   then `get_job` as usual while the job is unfinished.
5. Read the result with the same model file:

   ```bash
   VELOXQ_TOKEN=... VELOXQ_API_URL=... uv run <skill dir>/scripts/large_model.py result <job_id> --model problem.json
   ```

   It downloads the result file, reads it a block of samples at a time,
   and recomputes every sample's energy from the model. It writes
   `result.json` in the shape `get_result` returns and `summary.json` for
   the report, and prints the result without the samples. It fails on an
   energy mismatch beyond a constant offset, which is an error and not a
   result (see "Troubleshooting"). `--top` sets how many distinct best
   samples it keeps, 5 by default. Read the samples in the decode script of
   step 3, and do not print them into the conversation.

   Samples of more than a million values in total are not written into
   `result.json`. The printed line then has `samples_file`, a `.npz` beside
   it with the int8 matrix `samples` (one best sample per row, best first)
   and their `objective`. Read them with `np.load`.

   The download is deleted after the read. `--result-file result.h5` keeps
   it there, and a later run with the same option reads that file without
   downloading again. A result takes one byte per sample and variable, so
   4096 samples of a million variables are 4 GB on disk. The script reports
   its progress on stderr.
6. For the report of step 4, write the view to `view.json` in the decode
   script (`json.dump`) and upload it with the summary:

   ```bash
   VELOXQ_TOKEN=... VELOXQ_API_URL=... uv run <skill dir>/scripts/large_model.py report --view view.json
   ```

   It reads `summary.json` from the working directory (`--summary` names
   another one) and prints `summary_file_id`. Call the `report` tool with
   the `job_id` and that `summary_file_id`, and with neither `view` nor
   `spec`. Leave `--view` out for a raw model without domain meaning. The
   summary holds the sample statistics, the best sample and the model's
   coupling graph with exact counts, so the report shows what an inline
   model's report shows. Summary and view together stay below 5 MB.

The script holds the model in memory, about 100 bytes per coupling while
it loads. It never holds a result whole, so the number of samples does not
limit it.
