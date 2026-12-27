import * as fs from "node:fs";
import * as path from "node:path";
import { AssetHashType, DockerImage } from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";

const EXCLUDED_DIR_NAMES = new Set([
  "tests",
  "__pycache__",
  ".pytest_cache",
  ".mypy_cache",
  ".ruff_cache",
]);

function copyFilteredDir(srcDir: string, destDir: string): void {
  fs.mkdirSync(destDir, { recursive: true });
  for (const entry of fs.readdirSync(srcDir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (EXCLUDED_DIR_NAMES.has(entry.name)) {
        continue;
      }
      copyFilteredDir(
        path.join(srcDir, entry.name),
        path.join(destDir, entry.name),
      );
    } else if (entry.isFile()) {
      if (entry.name.endsWith(".pyc") || entry.name.endsWith(".pyo")) {
        continue;
      }
      fs.copyFileSync(
        path.join(srcDir, entry.name),
        path.join(destDir, entry.name),
      );
    }
  }
}

/**
 * Bundles the Python Lambda deployment package while preserving the top-level
 * `worker/` package directory (and `prompts/` when present) so that
 * `worker.<module>.handler` resolves identically in local pytest and AWS Lambda.
 *
 * By default, local bundling stages the Python source cleanly and offline for
 * fast `cdk synth` and Vitest runs. Set `CDK_DOCKER_BUNDLE=1` during deploy to
 * install AL2023 Python 3.12 runtime dependencies exported from `uv.lock`.
 */
export function createWorkerCode(repoRoot: string): lambda.Code {
  return lambda.Code.fromAsset(repoRoot, {
    assetHashType: AssetHashType.OUTPUT,
    bundling: {
      image: DockerImage.fromRegistry("ghcr.io/astral-sh/uv:python3.12-bookworm-slim"),
      command: [
        "bash",
        "-c",
        [
          "uv export --frozen --no-dev --no-editable --no-hashes -o /tmp/requirements.txt",
          "uv pip install --python-platform x86_64-manylinux2014 --python-version 3.12 --target /asset-output -r /tmp/requirements.txt",
          "cp -r /asset-input/worker /asset-output/worker",
          "rm -rf /asset-output/worker/tests",
          "find /asset-output/worker -type d -name __pycache__ -exec rm -rf {} +",
          "if [ -d /asset-input/prompts ]; then cp -r /asset-input/prompts /asset-output/prompts; fi",
        ].join(" && "),
      ],
      local: {
        tryBundle(outputDir: string): boolean {
          if (process.env["CDK_DOCKER_BUNDLE"] === "1") {
            return false;
          }
          const workerSrc = path.join(repoRoot, "worker");
          if (!fs.existsSync(workerSrc)) {
            throw new Error(`Worker source directory not found: ${workerSrc}`);
          }
          copyFilteredDir(workerSrc, path.join(outputDir, "worker"));

          const promptsSrc = path.join(repoRoot, "prompts");
          if (fs.existsSync(promptsSrc)) {
            copyFilteredDir(promptsSrc, path.join(outputDir, "prompts"));
          }
          return true;
        },
      },
    },
  });
}
