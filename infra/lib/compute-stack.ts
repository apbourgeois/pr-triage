import * as path from "node:path";
import { CfnOutput, Duration, RemovalPolicy, Stack, type StackProps } from "aws-cdk-lib";
import * as apigwv2 from "aws-cdk-lib/aws-apigatewayv2";
import * as apigwv2Integrations from "aws-cdk-lib/aws-apigatewayv2-integrations";
import type * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as lambdaEventSources from "aws-cdk-lib/aws-lambda-event-sources";
import * as logs from "aws-cdk-lib/aws-logs";
import type * as s3 from "aws-cdk-lib/aws-s3";
import * as sqs from "aws-cdk-lib/aws-sqs";
import * as ssm from "aws-cdk-lib/aws-ssm";
import type { Construct } from "constructs";
import { createWorkerCode } from "./lambda-bundling";

export interface ComputeStackProps extends StackProps {
  readonly runsTable: dynamodb.ITable;
  readonly evalsTable: dynamodb.ITable;
  readonly artifactsBucket: s3.IBucket;
  readonly repoRoot?: string;
}

export const SSM_PARAM_NAMES = {
  githubWebhookSecret: "/pr-triage/github-webhook-secret",
  llmApiKey: "/pr-triage/llm-api-key",
  githubToken: "/pr-triage/github-token",
} as const;

export class ComputeStack extends Stack {
  public readonly triageDlq: sqs.Queue;
  public readonly triageQueue: sqs.Queue;
  public readonly ingestLambda: lambda.Function;
  public readonly analysisWorkerLambda: lambda.Function;
  public readonly readApiLambda: lambda.Function;
  public readonly httpApi: apigwv2.HttpApi;

  constructor(scope: Construct, id: string, props: ComputeStackProps) {
    super(scope, id, props);

    const repoRoot = props.repoRoot ?? path.resolve(__dirname, "../..");
    const analysisTimeout = Duration.seconds(60);

    this.triageDlq = new sqs.Queue(this, "TriageDlq", {
      retentionPeriod: Duration.days(14),
      enforceSSL: true,
    });

    this.triageQueue = new sqs.Queue(this, "TriageQueue", {
      visibilityTimeout: Duration.seconds(analysisTimeout.toSeconds() * 6),
      enforceSSL: true,
      deadLetterQueue: {
        queue: this.triageDlq,
        maxReceiveCount: 3,
      },
    });

    // SecureString parameters encrypted with the default AWS-managed aws/ssm key.
    const githubWebhookSecretParam = ssm.StringParameter.fromSecureStringParameterAttributes(
      this,
      "GithubWebhookSecretParam",
      { parameterName: SSM_PARAM_NAMES.githubWebhookSecret },
    );
    const llmApiKeyParam = ssm.StringParameter.fromSecureStringParameterAttributes(
      this,
      "LlmApiKeyParam",
      { parameterName: SSM_PARAM_NAMES.llmApiKey },
    );
    const githubTokenParam = ssm.StringParameter.fromSecureStringParameterAttributes(
      this,
      "GithubTokenParam",
      { parameterName: SSM_PARAM_NAMES.githubToken },
    );

    const ingestLogGroup = new logs.LogGroup(this, "IngestLambdaLogGroup", {
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const analysisWorkerLogGroup = new logs.LogGroup(this, "AnalysisWorkerLogGroup", {
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const readApiLogGroup = new logs.LogGroup(this, "ReadApiLambdaLogGroup", {
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const workerCode = createWorkerCode(repoRoot);

    this.ingestLambda = new lambda.Function(this, "IngestLambda", {
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.X86_64,
      handler: "worker.ingest.handler",
      code: workerCode,
      timeout: Duration.seconds(10),
      memorySize: 256,
      logGroup: ingestLogGroup,
      environment: {
        QUEUE_URL: this.triageQueue.queueUrl,
        WEBHOOK_SECRET_PARAM: SSM_PARAM_NAMES.githubWebhookSecret,
      },
    });

    this.triageQueue.grantSendMessages(this.ingestLambda);
    githubWebhookSecretParam.grantRead(this.ingestLambda);

    this.analysisWorkerLambda = new lambda.Function(this, "AnalysisWorkerLambda", {
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.X86_64,
      handler: "worker.analysis_worker.handler",
      code: workerCode,
      timeout: analysisTimeout,
      memorySize: 512,
      logGroup: analysisWorkerLogGroup,
      environment: {
        RUNS_TABLE_NAME: props.runsTable.tableName,
        ARTIFACTS_BUCKET: props.artifactsBucket.bucketName,
        LLM_API_KEY_PARAM: SSM_PARAM_NAMES.llmApiKey,
        GITHUB_TOKEN_PARAM: SSM_PARAM_NAMES.githubToken,
        PROMPT_VERSION: "v1",
        MODEL_ID: "gemini-helium",
        THINKING_LEVEL: "low",
      },
    });

    this.analysisWorkerLambda.addEventSource(
      new lambdaEventSources.SqsEventSource(this.triageQueue, {
        batchSize: 1,
        maxConcurrency: 5,
        reportBatchItemFailures: true,
      }),
    );

    props.runsTable.grantReadWriteData(this.analysisWorkerLambda);
    props.artifactsBucket.grantReadWrite(this.analysisWorkerLambda, "traces/*");
    llmApiKeyParam.grantRead(this.analysisWorkerLambda);
    githubTokenParam.grantRead(this.analysisWorkerLambda);

    this.readApiLambda = new lambda.Function(this, "ReadApiLambda", {
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.X86_64,
      handler: "worker.read_api.handler",
      code: workerCode,
      timeout: Duration.seconds(15),
      memorySize: 256,
      logGroup: readApiLogGroup,
      environment: {
        RUNS_TABLE_NAME: props.runsTable.tableName,
        EVALS_TABLE_NAME: props.evalsTable.tableName,
        ARTIFACTS_BUCKET: props.artifactsBucket.bucketName,
        DLQ_URL: this.triageDlq.queueUrl,
      },
    });

    props.runsTable.grantReadData(this.readApiLambda);
    props.evalsTable.grantReadData(this.readApiLambda);
    props.artifactsBucket.grantRead(this.readApiLambda);
    this.readApiLambda.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sqs:GetQueueAttributes"],
        resources: [this.triageDlq.queueArn],
      }),
    );

    this.httpApi = new apigwv2.HttpApi(this, "PrTriageHttpApi", {
      apiName: "pr-triage-http-api",
    });

    const ingestIntegration = new apigwv2Integrations.HttpLambdaIntegration(
      "IngestLambdaIntegration",
      this.ingestLambda,
    );
    const readApiIntegration = new apigwv2Integrations.HttpLambdaIntegration(
      "ReadApiLambdaIntegration",
      this.readApiLambda,
    );

    this.httpApi.addRoutes({
      path: "/webhooks/github",
      methods: [apigwv2.HttpMethod.POST],
      integration: ingestIntegration,
    });
    this.httpApi.addRoutes({
      path: "/api/runs",
      methods: [apigwv2.HttpMethod.GET],
      integration: readApiIntegration,
    });
    this.httpApi.addRoutes({
      path: "/api/runs/{run_id}",
      methods: [apigwv2.HttpMethod.GET],
      integration: readApiIntegration,
    });
    this.httpApi.addRoutes({
      path: "/api/evals",
      methods: [apigwv2.HttpMethod.GET],
      integration: readApiIntegration,
    });

    new CfnOutput(this, "HttpApiUrl", {
      value: this.httpApi.apiEndpoint,
    });
  }
}
