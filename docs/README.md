# OpenKitsune Documentation

Welcome to the OpenKitsune documentation.

## Quick Links

| Document | Description |
|----------|-------------|
| [Getting Started](getting-started.md) | Installation and first steps |
| [Architecture](architecture/README.md) | System design and components |
| [Configuration](configuration.md) | All configuration options |

## Setup Tutorials

| Tutorial | Description |
|----------|-------------|
| ⭐ [LLM Provider Setup](llm-provider-setup-tutorial.md) | API Key registration, endpoint config, multi-endpoint Failover for all major providers |
| ⭐ [IM Channel Setup](im-channel-setup-tutorial.md) | Step-by-step tutorial for Telegram, Feishu, DingTalk, WeCom, QQ Official Bot, OneBot |
| [Configuration Guide](configuration-guide.md) | Desktop app quick setup & full setup walkthrough |

## Guides

| Guide | Description |
|-------|-------------|
| [Skills System](skills.md) | Creating and using skills |
| [IM Channels Reference](im-channels.md) | IM channels technical reference (media matrix, architecture) |
| [MCP Tools](configuration-guide.md) | MCP tool configuration (see the MCP tools section) |
| [Agent Architecture & Persona](adr/0003-agent-architecture.md) | Agent layering, persona compilation and runtime boundaries |
| [Testing](testing.md) | Test framework and coverage |
| [Account and Marketplace Sessions](openakita-account-pkce.md) | Desktop login, identity continuation, storage and installation behavior |

## Additional Resources

| Resource | Location |
|----------|----------|
| [Deployment Guide](deploy.md) | Production deployment |
| [Memory Migration v4](memory_migration_v4.md) | v1.27 → v1.28 memory schema upgrade & rollback guide |
| [Contributing](../CONTRIBUTING.md) | How to contribute |
| [Changelog](../CHANGELOG.md) | Version history |
| [Security](../SECURITY.md) | Security policy |

## Documentation Structure

```
docs/
├── README.md                        # This file
├── getting-started.md               # Quick start guide
├── architecture/                    # Runtime architecture and design docs
│   └── README.md                    # Architecture index
├── adr/                             # Architecture decision records
├── configuration.md                 # Configuration reference
├── configuration-guide.md           # Desktop app setup walkthrough
├── llm-provider-setup-tutorial.md   # LLM provider setup tutorial
├── im-channel-setup-tutorial.md     # IM channel setup tutorial
├── im-channels.md                   # IM channels technical reference
├── skills.md                        # Skills system guide
├── testing.md                       # Testing guide
├── deploy.md                        # Deployment guide
├── api/                             # API reference
├── follow-ups/                      # Deferred work roadmap
├── analysis/                        # Retrospective and sync reports
├── release-notes/                   # Version release notes
├── revamp/                          # Refactor records
├── troubleshooting/                 # Troubleshooting guides
└── assets/                          # Images and diagrams
```

## Contributing to Docs

Found an error or want to improve the documentation?

1. Fork the repository
2. Edit the relevant markdown files
3. Submit a pull request

See [CONTRIBUTING.md](../CONTRIBUTING.md) for details.
