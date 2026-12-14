<p align="center"><img src="docs/logo.png" alt="Dirt2 to STJ" width="360"></p>

# Dirt2 to STJ

Converts **DiRT Rally 2.0** stages, read from your own installation, into:

- an editable **Blender** scene, and
- an **STJ** track ([Standard Track JSON](https://github.com/RFloEng/STJ-Standard-Track-Json): OpenUSD plus the STJ document).

User guide (in Spanish): [src/README.md](src/README.md).

## Read this first

- This repository contains **no game content**: no models, textures, shaders, audio, stage data or binaries of the game.
  You need your own legally obtained copy of DiRT Rally 2.0.
- **Do not share what the tool extracts or converts.** Those files are copyrighted by Codemasters / Electronic Arts.
  The licence of this repository covers its source code only, not anything produced from the game.
- **No decryption keys are included.** DiRT Rally 2.0's archives are encrypted, and each user's keys must come from
  their own installation: when you run the extractor, it reads them from your `dirtrally2.exe`. Do not add keys to
  this repository, a fork, an issue or a pull request.
- The game's licence agreement may restrict extracting or decrypting data, or reverse engineering. Whether you may do
  that depends on the agreement you accepted and on the law where you live. That is your responsibility.
- Not affiliated with, endorsed by or sponsored by Codemasters, Electronic Arts or the Blender Foundation.
  *DiRT* and *DiRT Rally* are trademarks of their owners and are used here only to say what the tool reads.

## Build

The extractor, `dr2-extract`, belongs to [acr-extrastages](https://github.com/cherrymcgerry/acr-extrastages).
It is not copied here: clone it and apply this repository's patch.

Needs Git, the .NET 10 SDK and Windows PowerShell. Run from the folder that holds this repository:

```powershell
git clone https://github.com/cherrymcgerry/acr-extrastages
git -C acr-extrastages checkout 387a4db
git -C acr-extrastages -c core.autocrlf=false apply --whitespace=nowarn ..\Dirt2_to_STJ\src\patches\dr2-extract-dr2stageimporter.patch
powershell -NoProfile -ExecutionPolicy Bypass -File acr-extrastages\scripts\bootstrap.ps1
dotnet publish acr-extrastages\tools\dr2-extract\Dr2Extract.csproj -c Release -r win-x64 --self-contained -p:NuGetAudit=false -o dr2-extract-publish
powershell -NoProfile -ExecutionPolicy Bypass -File Dirt2_to_STJ\src\build_package.ps1 -Dr2Extract "$PWD\dr2-extract-publish" -Repo "$PWD\acr-extrastages"
```

The package is written to `src\dist\`.

## Licence

[Apache-2.0](LICENSE), see also [NOTICE](NOTICE). Third-party software and its licences: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
