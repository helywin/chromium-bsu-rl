# The repository's development image supplies the native toolchain and .venv.
ARG BASE_IMAGE=chromium-bsu-rl:local
FROM ${BASE_IMAGE}
WORKDIR /opt/chromium-bsu-rl
COPY --chown=chromiumrl:chromiumrl training/requirements.txt training/
RUN .venv/bin/python -m pip install --no-cache-dir --disable-pip-version-check -r training/requirements.txt
COPY --chown=chromiumrl:chromiumrl game/ game/
COPY --chown=chromiumrl:chromiumrl chromium_rl/ chromium_rl/
COPY --chown=chromiumrl:chromiumrl scripts/build_chromium_rl.sh scripts/
COPY --chown=chromiumrl:chromiumrl LICENSE.md .
COPY --chown=chromiumrl:chromiumrl training/ training/
RUN bash training/build.sh && .venv/bin/python -m unittest training.test_agents training.test_native
ENTRYPOINT [".venv/bin/python", "-m"]
CMD ["training.campaign", "--help"]
