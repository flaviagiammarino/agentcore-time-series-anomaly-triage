import os
import json
import boto3
import pandas as pd
from typing import Literal
from pydantic import BaseModel, Field
from influxdb_client_3 import InfluxDBClient3
from boto3.dynamodb.conditions import Attr, Key
from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from strands import Agent, tool

# Bedrock model ID
MODEL_ID = os.environ["MODEL_ID"]

# Bedrock knowledge base ID
KNOWLEDGE_BASE_ID = os.environ["KNOWLEDGE_BASE_ID"]

# SNS topic ARN
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]

# DynamoDB table with the decisions of the agent
DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE"]

# InfluxDB endpoint, port and database
INFLUXDB_ENDPOINT = os.environ["INFLUXDB_ENDPOINT"]
INFLUXDB_PORT = os.environ["INFLUXDB_PORT"]
INFLUXDB_DATABASE = os.environ["INFLUXDB_DATABASE"]

# InfluxDB table with the readings, the reconstructions and the anomaly flags
INFLUXDB_TABLE = os.environ["INFLUXDB_TABLE"]

# ARN of the Secrets Manager secret with the InfluxDB token
INFLUXDB_SECRET_ARN = os.environ["INFLUXDB_SECRET_ARN"]

# Bedrock knowledge base runtime client
bedrock_agent_runtime = boto3.client("bedrock-agent-runtime")

# SNS client
sns = boto3.client("sns")

# DynamoDB table with the decisions of the agent
decisions_table = boto3.resource("dynamodb").Table(DYNAMODB_TABLE)

# InfluxDB client, using the token stored in Secrets Manager. The token is read once, when the agent
# starts, so if the token is rotated a running session keeps using the old one until it ends. In
# production, the client would be created again when the database rejects the token, and the old
# token would be kept valid for a grace period after the rotation.
influxdb = InfluxDBClient3(
    host=f"https://{INFLUXDB_ENDPOINT}:{INFLUXDB_PORT}",
    token=json.loads(
        boto3.client("secretsmanager").get_secret_value(SecretId=INFLUXDB_SECRET_ARN).get("SecretString")
    )["token"],
    database=INFLUXDB_DATABASE,
)


@tool
def get_device_readings(device_id: str, start_time: str, end_time: str, interval_minutes: int) -> list[dict]:
    """
    Get the readings of a device over a period of time, aggregated over intervals of a given length.

    The readings of the device between `start_time` and `end_time` are read from the time series
    database, together with the expected readings reconstructed by the anomaly detection model
    and the flags indicating when the absolute difference between the two is above the calibrated
    threshold of the device.

    The readings are grouped into consecutive intervals of `interval_minutes` minutes, starting
    from `start_time`. There is one reading per minute, so an interval of one minute returns the
    individual readings.

    Returns the intervals in chronological order, each with its start time (UTC), the number of
    readings, the minimum, mean and maximum of the observed readings, the mean of the expected
    readings and the number of flagged readings. The intervals with no readings are left out.
    At most 200 intervals are returned, starting from `start_time`.

    Args:
        device_id: ID of the device, for instance "A".
        start_time: Start of the period, in UTC, formatted as "YYYY-MM-DD HH:MM:SS".
        end_time: End of the period, in UTC, formatted as "YYYY-MM-DD HH:MM:SS".
        interval_minutes: Length of the intervals, in minutes.
    """
    # Get the start and the end of the period
    start = pd.Timestamp(start_time).tz_localize(None)
    end = pd.Timestamp(end_time).tz_localize(None)

    # Check that the period is not empty
    if end < start:
        raise ValueError("The end time cannot be before the start time.")

    # Check that the intervals are not shorter than the time between two readings
    if interval_minutes < 1:
        raise ValueError("The interval must be of at least one minute.")

    # Aggregate the readings of the device over the intervals. The values provided by the model
    # are passed as query parameters, such that they cannot change the query.
    intervals = influxdb.query_dataframe(
        # Start of the interval that each reading falls into, counted from the start of the period
        f"SELECT DATE_BIN(CAST($interval AS INTERVAL), time, CAST($start_time AS TIMESTAMP)) AS start_time, "
        # Number of readings in the interval
        f"COUNT(value) AS num_readings, "
        # Minimum, mean and maximum of the observed readings
        f"MIN(value) AS observed_min, "
        f"AVG(value) AS observed_mean, "
        f"MAX(value) AS observed_max, "
        # Mean of the readings expected by the anomaly detection model
        f"AVG(reconstruction) AS expected_mean, "
        # Number of readings flagged as anomalous
        f"SUM(CASE WHEN flag THEN 1 ELSE 0 END) AS num_flagged "
        # Table with the readings, the reconstructions and the flags
        f"FROM {INFLUXDB_TABLE} "
        # Keep the readings of the device over the period, where the end is included
        f"WHERE id = $device_id "
        f"AND time >= $start_time "
        f"AND time <= $end_time "
        # Return one row per interval, in chronological order
        f"GROUP BY start_time "
        f"ORDER BY start_time "
        # Cap the number of intervals, such that the output of the tool does not fill the context
        # window of the model with too many readings
        f"LIMIT 200",
        query_parameters={
            "device_id": device_id,
            "start_time": f"{start.isoformat()}Z",
            "end_time": f"{end.isoformat()}Z",
            "interval": f"{interval_minutes} minutes",
        },
    )

    # Return the intervals, with the times as strings and the values rounded to two decimals
    return [
        {
            "start_time": str(pd.Timestamp(row["start_time"]).tz_localize(None)),
            "num_readings": int(row["num_readings"]),
            "observed_min": round(float(row["observed_min"]), 2),
            "observed_mean": round(float(row["observed_mean"]), 2),
            "observed_max": round(float(row["observed_max"]), 2),
            "expected_mean": round(float(row["expected_mean"]), 2),
            "num_flagged": int(row["num_flagged"]),
        }
        for _, row in intervals.iterrows()
    ]


@tool
def retrieve_reports(
        query: str,
        device_ids: list[str] | None = None,
        report_types: list[str] | None = None,
        status: str | None = None,
        filed_after: str | None = None,
) -> list[dict]:
    """
    Search the maintenance, incident and inspection reports of the devices, together with the
    site-level notices.

    Returns the five reports that are most similar to the query, each with its ID, type, device,
    status, text and similarity score. The filters are optional and are applied together: a report
    is returned only if it matches all the filters that are provided. Without filters, all the
    reports are searched.

    Args:
        query: Text that the reports are compared with, for instance "fault on device B".
        device_ids: Devices of the reports, for instance ["C", "D"]. The site-level notices, which
            can affect several devices, have device "site" and are returned only if "site" is in
            the list, for instance ["C", "site"].
        report_types: Types of the reports, among "incident", "inspection", "maintenance" and "notice".
        status: Status of the reports, "open" or "closed" for the incident reports and "planned"
            for the other reports.
        filed_after: Time after which the reports were filed, in UTC, formatted as
            "YYYY-MM-DD HH:MM:SS". This is the time at which a report was filed, which can be
            later than the time of the work or of the event that the report describes.
    """
    # Define the search configuration: return the five closest reports, keeping only those that match
    # all the filters provided by the model
    search_configuration = {"numberOfResults": 5}
    filters = [
        ("device_id", "in", device_ids),
        ("report_type", "in", report_types),
        ("status", "equals", status),
        ("created_time", "greaterThan", filed_after and int(pd.to_datetime(filed_after, utc=True).timestamp())),
    ]
    conditions = [{operator: {"key": key, "value": value}} for key, operator, value in filters if value]
    if conditions:
        search_configuration["filter"] = conditions[0] if len(conditions) == 1 else {"andAll": conditions}

    # Search the knowledge base: the query is embedded and compared with the embeddings of the reports,
    # and the reports that match the filters are returned in decreasing order of similarity
    response = bedrock_agent_runtime.retrieve(
        knowledgeBaseId=KNOWLEDGE_BASE_ID,
        retrievalQuery={"text": query},
        retrievalConfiguration={"vectorSearchConfiguration": search_configuration},
    )

    # Return the metadata, the text and the similarity score of each report. The reports are not split
    # into chunks, so each result is a full report, and the score measures how close it is to the query
    return [
        {
            "report_id": result["metadata"].get("report_id"),
            "report_type": result["metadata"].get("report_type"),
            "device_id": result["metadata"].get("device_id"),
            "status": result["metadata"].get("status"),
            "text": result["content"]["text"],
            "score": result["score"],
        }
        for result in response["retrievalResults"]
    ]


@tool
def get_decisions(device_id: str, start_time: str, end_time: str) -> list[dict]:
    """
    Get the decisions taken on the anomalies of a device over a period of time.

    Each time that anomalies are triaged, the decisions are saved to the decisions table. The decisions
    on the anomalies of the device that were detected between `start_time` and `end_time` are read
    from the table. An anomaly that lasts across several detection times has one decision for each
    of them.

    Returns the decisions from the most recent to the oldest, each with the detection time (UTC),
    the start and end time of the anomaly (UTC), the decision, the IDs of the reports that account
    for the anomaly, the reason and whether a notification was sent to the engineers at that
    detection time. At most 50 decisions are returned.

    Args:
        device_id: ID of the device, for instance "A".
        start_time: Start of the period, in UTC, formatted as "YYYY-MM-DD HH:MM:SS".
        end_time: End of the period, in UTC, formatted as "YYYY-MM-DD HH:MM:SS". The decisions
            taken at this time are included.
    """
    # Get the start and the end of the period, in the format of the detection times saved in the table
    start = str(pd.Timestamp(start_time).tz_localize(None))
    end = str(pd.Timestamp(end_time).tz_localize(None))

    # Get the decisions on the device, from the most recent to the oldest, keeping the ones with
    # a detection time in the period
    response = decisions_table.query(
        KeyConditionExpression=Key("device_id").eq(device_id),
        FilterExpression=Attr("detection_time").between(start, end),
        ScanIndexForward=False,
    )

    # Return the 50 most recent decisions
    fields = ["detection_time", "start_time", "end_time", "decision", "report_ids", "reason", "notified"]
    return [{field: item[field] for field in fields} for item in response["Items"][:50]]


# IDs of the notifications sent during the current invocation. AgentCore Runtime runs each session
# in its own environment, so only one invocation at a time uses this list.
notifications = []


@tool
def send_notification(subject: str, message: str) -> dict:
    """
    Send a notification to the engineers.

    Returns the ID of the message that was sent.

    Args:
        subject: Subject line of the notification, of at most 100 characters.
        message: Body of the notification, in plain text.
    """
    # Publish the notification to the SNS topic, cutting the subject to the maximum length accepted by SNS
    response = sns.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=subject[:100],
        Message=message,
    )

    # Record that a notification was sent, such that the decision does not rely on the model to report it
    notifications.append(response["MessageId"])

    # Return the ID of the message
    return {"message_id": response["MessageId"]}


# System prompt of the agent
SYSTEM_PROMPT = (
    # Role of the agent
    "You triage anomalies detected in the readings of a set of devices. "
    "For each anomaly you decide whether the engineers already know about it or whether it needs their attention.\n\n"

    # Input of the agent
    "You receive the detection time and one anomaly. The anomaly has a device ID, a start and end time (UTC), "
    "the mean of the observed readings over the interval, the mean of the readings expected by the anomaly "
    "detection model over the interval, the largest absolute difference between the two and the threshold of the "
    "device. An anomaly that is still in progress is received again at the following detection times, with the "
    "readings added since.\n\n"

    # Possible decisions
    "Use the tools to investigate the anomaly, then classify it as:\n"
    "- \"explained\": a report describes work or an event that accounts for the anomaly.\n"
    "- \"known\": the anomaly is a recurrence of a problem for which an incident is still open.\n"
    "- \"unexplained\": everything else.\n\n"

    # When to notify the engineers
    "Send a notification to the engineers if the anomaly is unexplained and they have not already been notified "
    "about it, and only in that case. "
    "When in doubt, classify the anomaly as unexplained.\n\n"

    # Output of the agent
    "End with your decision on the anomaly."
)


class Decision(BaseModel):
    """
    Outcome of the triage of the anomaly.

    Used as the structured output model of the agent: the model is required to end the investigation
    by filling in this object, which is validated and saved to the decisions table. It contains only
    what the model decides: the anomaly that the decision refers to is taken from the input, and
    whether the engineers were notified is taken from the calls to the notification tool.
    """
    # Decision, which can only take one of the three values
    decision: Literal["explained", "known", "unexplained"] = Field(description="Decision on the anomaly.")

    # Reports and reason behind the decision
    report_ids: list[str] = Field(
        description="IDs of the reports that account for the anomaly. Empty if the anomaly is unexplained."
    )
    reason: str = Field(description="Reason for the decision, in one or two sentences.")


# Create the AgentCore app
app = BedrockAgentCoreApp()


# Define the entrypoint, which is the function that AgentCore runs when the agent is invoked
@app.entrypoint
def invoke(payload: dict, context: RequestContext):
    # Get the detection time and the anomaly to triage
    detection_time = str(pd.Timestamp(payload["detection_time"]).tz_localize(None))
    anomaly = payload["anomaly"]

    # Create a new agent for each invocation. The agent does not keep the previous conversations:
    # what it knows about the past comes from the tools.
    agent = Agent(
        model=MODEL_ID,
        tools=[get_device_readings, retrieve_reports, get_decisions, send_notification],
        system_prompt=SYSTEM_PROMPT,
    )

    # Build the prompt from the detection time and the anomaly
    prompt = (
        f"Detection time: {detection_time} UTC\n\n"
        f"Anomaly:\n{json.dumps(anomaly, indent=2)}"
    )

    # Run the agent, which returns its decision in the format defined above
    notifications.clear()
    output = agent(prompt, structured_output_model=Decision).structured_output

    # Build the decision. The device and the times are the ones received from the anomaly detection
    # job, and the notification is the one recorded by the tool, so neither is reported by the model.
    decision = {
        "device_id": anomaly["device_id"],
        "start_time": anomaly["start_time"],
        "end_time": anomaly["end_time"],
        "decision": output.decision,
        "report_ids": output.report_ids if output.decision != "unexplained" else [],
        "reason": output.reason,
        "notified": len(notifications) > 0,
    }

    # Save the decision to DynamoDB, together with the detection time and with the session ID, which
    # identifies the invocation in the traces. The sort key is the detection time followed by the
    # start time of the anomaly, such that the decisions taken on the same anomaly at different
    # detection times are all kept.
    decisions_table.put_item(
        Item={
            **decision,
            "decision_id": f"{detection_time}#{anomaly['start_time']}",
            "detection_time": detection_time,
            "session_id": context.session_id,
        }
    )

    # Return the decision
    return {"decision": decision}


# Run the AgentCore app, which listens for invocations on port 8080
if __name__ == "__main__":
    app.run()