# Security

Keep `URUN_API_KEY` in the worker environment, never in a browser client. Only send participant audio to an inference endpoint you trust. Revoke exposed credentials immediately; removing them from a file does not remove them from Git history.

Report suspected vulnerabilities privately using GitHub's **Report a vulnerability** option if available, or request a private reporting channel through [uRun's contact page](https://urun.sh/contact). Do not post credentials, recordings or vulnerability details in public issues. Include the affected version, impact, and a minimal reproduction using synthetic data in your private report.
