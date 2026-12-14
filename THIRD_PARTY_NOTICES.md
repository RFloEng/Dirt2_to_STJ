# Third-party notices

No third-party binary and no game content is distributed in this repository.

| Component | Licence | How it is used |
|---|---|---|
| [acr-extrastages](https://github.com/cherrymcgerry/acr-extrastages), Copyright (c) 2026 ACR Extra Stages contributors | MIT OR Apache-2.0 | `dr2-extract` and `config/surface-map.toml` are built from its sources at commit `387a4db`. `src/patches/dr2-extract-dr2stageimporter.patch` modifies them and quotes parts of them. |
| [ego.nefsedit](https://github.com/EgoEngineModding/ego.nefsedit), Copyright (c) 2020 victorbush | MIT | Cloned at build time. acr-extrastages patches it. |
| [Ego-Engine-Modding](https://github.com/EgoEngineModding/Ego-Engine-Modding), Copyright (c) 2017 Petar Tasev | MIT | Cloned at build time. The patch above adds a fix to it. |

The libraries that `dr2-extract` pulls in when it is built are listed in acr-extrastages' own
`THIRD_PARTY_NOTICES.md`, which the packaging script copies into the package, along with the licences above.

The real-world coordinates of the rally locations in `src/dr2_stage_importer.py` were compiled from the public Google My
Maps [Dirt Rally 2.0 Real Life locations](https://www.google.com/maps/d/viewer?mid=1R7NXxYh7wEQGL4DZzWZdCmnoyHyKcoz8)
by Nizcik. The map itself is not included.

The logo's text is set in Montserrat (SIL Open Font License 1.1); the font is not included.

## MIT licence of the components above

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit
persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
