# Agent Shift Shorts: OAuth privacy notice

Agent Shift Shorts is a channel-owner-operated automation for preparing, reviewing and publishing original videos to the owner's YouTube channel. It is intended for the channel owner, not as a multi-user service.

## Google user data

The application requests YouTube video upload and read-only YouTube Analytics access. It uses upload access to submit reviewed videos to the authorized channel and uses analytics access to measure channel performance and inform future production. It does not request Gmail, Contacts, Drive, or unrelated Google account data.

The Google OAuth client and authorized token are stored locally and in a restricted GitHub Actions secret so the automation can run. Credentials are not intended for repository files or Telegram messages. Video production logs, project state, and derived channel-performance reports are stored by the pipeline in its GitHub repository, whose current visibility is public. The channel owner should not authorize a channel whose metrics they do not wish to expose. Telegram receives workflow status and approved media. Google and YouTube process the upload and analytics requests under their own policies.

The owner can stop automated uploads through the repository's configuration, revoke OAuth access at https://myaccount.google.com/connections, and remove the repository's stored authorization secret. Revocation stops future authorized requests; it does not itself remove existing videos or previously recorded reports. The owner controls retention of repository history, reports, and artifacts.

The use of information received from Google APIs will adhere to the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including the Limited Use requirements. Google user data is used for the channel's own upload and performance-management functions, not for advertising or sale to data brokers.

For questions or access/deletion requests, contact the repository owner through [Agent Shift Shorts](https://github.com/bsaisuryacharan/agentshift-shorts).
