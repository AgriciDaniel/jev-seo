# Security

- API keys are read from the environment, then from the file named in `JEVSEO_ENV_FILE`, then from `.env` in the working directory, then from `.env` in this repository. The first one that defines the key wins. They are never printed, logged or written to reports. `jevseo doctor` reports only whether a key is present.
- The crawler refuses hosts that resolve to private, loopback, link-local or reserved addresses, and re-checks every redirect hop.
- Content fetched from audited sites is treated as data, never as instructions.
- To report a vulnerability, use "Report a vulnerability" on the Security tab of this repository. If that button is not there, open an issue that says only that you have a security report, without any details, and wait for a private channel.
