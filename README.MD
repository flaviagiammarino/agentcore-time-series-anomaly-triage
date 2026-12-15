# Triaging time series anomalies with an agent on Amazon Bedrock AgentCore

This Amazon Bedrock AgentCore agent triages the anomalies flagged by a time series anomaly detection model in the readings of a set of devices. 
For each anomaly, it examines the readings stored in Amazon Timestream for InfluxDB and searches the reports filed by the engineers in an Amazon Bedrock knowledge base. 

It then classifies the anomaly as explained (a report describes work or an event that accounts for it), known (it is a recurrence of a problem for which an incident is still open) or unexplained (everything else), and notifies the engineers through Amazon SNS only about the unexplained anomalies. 

The agent is built with Strands Agents, runs in a custom container on AgentCore Runtime, and is instrumented with OpenTelemetry, such that its traces are stored in Amazon CloudWatch. The time series anomaly detection model used for flagging the anomalies is deployed to an Amazon SageMaker real-time endpoint as described in [this repository](https://github.com/flaviagiammarino/sagemaker-moment-anomaly-detection).

![Architecture diagram](https://flavia-giammarino-blog.s3.eu-west-2.amazonaws.com/agentcore-time-series-anomaly-triage/agentcore-time-series-anomaly-triage-architecture.png)

## Deployment

The agent is deployed in three steps.

1. **Create the supporting infrastructure with AWS CloudFormation**

   From the repository root, with the AWS CLI configured, run

   ```bash
   aws cloudformation create-stack \
     --stack-name time-series-anomaly-triage \
     --template-body file://template.yaml \
     --capabilities CAPABILITY_IAM \
     --parameters \
       ParameterKey=VpcId,ParameterValue=<vpc-id> \
       ParameterKey=SubnetIds,ParameterValue=<subnet-id-1>\\,<subnet-id-2>\\,<subnet-id-3> \
       ParameterKey=ModelImageUri,ParameterValue=<model-image-uri> \
       ParameterKey=ModelDataUrl,ParameterValue=<model-data-url> \
       ParameterKey=NotificationEmail,ParameterValue=<email-address>
   ```

   which creates the Timestream for InfluxDB cluster, the Bedrock knowledge base with its S3 bucket and S3 vector index, 
   the SageMaker real-time endpoint with the time series anomaly detection model, the DynamoDB tables for the anomaly thresholds and for the decisions of the agent, 
   the SNS topic, and the ECR repository and the IAM execution role of the agent. The subscription to the SNS topic needs to be confirmed from the email that SNS sends to the address.

2. **Build the container image of the agent and push it to Amazon ECR**

   With Docker running, run

   ```bash
   bash agent/build_and_push.sh <region> <repository-uri>
   ```

   which pushes the image `<repository-uri>:latest` to the ECR repository created by the stack (output `AgentRepositoryUri`).

3. **Create an AgentCore Runtime from the container image in ECR**

   The runtime is created with the `CreateAgentRuntime` API.
   The runtime uses the execution role created by the stack (output `AgentRoleArn`), 
   and receives the resources used by the agent as environment variables: 
   the Bedrock model (`MODEL_ID`), the knowledge base (`KNOWLEDGE_BASE_ID`), the SNS topic (`SNS_TOPIC_ARN`), the DynamoDB table with the decisions (`DYNAMODB_TABLE`), 
   and the InfluxDB endpoint, port, database, table and secret (`INFLUXDB_ENDPOINT`, `INFLUXDB_PORT`, `INFLUXDB_DATABASE`, `INFLUXDB_TABLE`, `INFLUXDB_SECRET_ARN`).

## Usage

The agent is invoked with the `InvokeAgentRuntime` API.

### Input

The input is a JSON object with the detection time (UTC) and the anomaly to triage. Each invocation triages one anomaly.
The anomaly has the ID of the device, the times of its first and last flagged readings (UTC), the number of flagged readings, 
the means of the observed and of the expected readings, the largest absolute difference between the two, and the anomaly threshold of the device.

```json
{
  "detection_time": "2026-12-01 19:45:00",
  "anomaly": {
    "device_id": "B",
    "start_time": "2026-12-01 19:40:00",
    "end_time": "2026-12-01 19:41:00",
    "num_readings": 2,
    "observed_mean": 116.55,
    "expected_mean": 61.97,
    "max_absolute_error": 54.83,
    "threshold": 20.71
  }
}
```

### Output

The output is a JSON object with the decision on the anomaly.
The decision has the device and the times of the anomaly, as received, the decision (`explained`, `known` or `unexplained`), 
the IDs of the reports that account for the anomaly, the reason for the decision, and whether a notification was sent to the engineers during the invocation.

```json
{
  "decision": {
    "device_id": "B",
    "start_time": "2026-12-01 19:40:00",
    "end_time": "2026-12-01 19:41:00",
    "decision": "unexplained",
    "report_ids": [],
    "reason": "Device B showed a two-minute spike to ~117 (19:40-19:41 UTC) against an expected ~62, then returned to normal at 19:42. No maintenance, inspection, incident, or site notice report accounts for it, no open incident exists for device B, and no prior decision or notification exists for this anomaly. Engineers have been notified.",
    "notified": true
  }
}
```

## Notes

- The agent reads the readings from an InfluxDB table with the device (`id`), the time (`time`), the observed value (`value`), 
  the value expected by the time series anomaly detection model (`reconstruction`) and whether the reading was flagged as anomalous (`flag`).
  The table is written by the job that detects the anomalies with the SageMaker model.
- The reports are text files, each with a metadata file with the ID of the report (`report_id`), its type (`report_type`), the device that it refers to (`device_id`), 
  its status (`status`) and the time at which it was filed (`created_time`). The agent can use these attributes as filters when it searches the knowledge base.
- The decisions of the agent are saved to DynamoDB with the detection time and the session ID, and are read back by the agent in the following invocations.
  The language model returns only the decision, the reports and the reason: the device and the times are taken from the input, and whether the engineers were notified is recorded by the notification tool.
- The traces of the agent are stored in CloudWatch only if [Transaction Search](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Enable-TransactionSearch.html) is enabled, 
  and can be searched by session ID under *GenAI Observability* > *Bedrock AgentCore*.
- The AWS account needs access to the language model (Amazon Ergo) and to the embedding model (Titan Text Embeddings V2) in Amazon Bedrock, 
  and the Timestream for InfluxDB cluster needs a VPC with one subnet for each availability zone.
