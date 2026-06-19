# Requirements Document

## Introduction

The URL Shortener and Analytics system is a Bitly-style service that converts long URLs into short codes, redirects visitors from short codes back to the original URLs, and records click analytics for each short link. The system is built using Clean Architecture and the Command Query Responsibility Segregation (CQRS) pattern: write operations (create link, deactivate link, record click event) target a Write Database, while read operations (resolve short code, view analytics) target a separate Read Database optimized for fast lookup. Every redirect emits a LinkClicked event that is processed asynchronously by a Projector to update the Read Database, providing eventual consistency. All client interactions are exposed through a REST API over HTTP, both databases are persisted using SQLite (two separate files), and data SHALL survive application restarts.

## Glossary

- **System**: The complete URL Shortener and Analytics application.
- **Command_API**: The REST endpoints that accept write operations (create link, deactivate link).
- **Query_API**: The REST endpoints that accept read operations (resolve short code redirect, view analytics).
- **Write_DB**: The primary SQLite database file that stores authoritative link records and their active/inactive status.
- **Read_DB**: The separate SQLite database file optimized for read access, containing the short_code-to-long_URL mapping and click counters.
- **Short_Code**: A unique, URL-safe string that identifies a shortened link, consisting of 7 to 10 characters from the character set [A-Z, a-z, 0-9].
- **Long_URL**: The original destination URL provided by the user when creating a short link, between 1 and 2048 characters using the http or https scheme with a non-empty host.
- **Link**: A record consisting of a Short_Code, a Long_URL, an active/inactive status, and a creation timestamp.
- **LinkClicked_Event**: An internal event emitted whenever a redirect is performed for an active Short_Code; carries the Short_Code, timestamp, and request metadata available to the redirect handler.
- **Event_Bus**: The internal mechanism that transports LinkClicked_Events from the redirect handler to the Projector.
- **Projector**: The consumer component that subscribes to LinkClicked_Events and updates the Read_DB analytics.
- **Analytics_Record**: The aggregated data stored in the Read_DB for a Short_Code, including total click count and last clicked timestamp.
- **REST_Client**: Any HTTP client that interacts with the System through the REST API.
- **Active_Link**: A Link whose status is "active".
- **Inactive_Link**: A Link whose status is "inactive".

## Requirements

### Requirement 1: Create Short Link

**User Story:** As a REST_Client, I want to submit a Long_URL and receive a Short_Code, so that I can share a short link that resolves to my original URL.

#### Acceptance Criteria

1. WHEN the Command_API receives a POST request to create a short link with a Long_URL that uses the http or https scheme, contains a non-empty host, and is between 1 and 2048 characters in length, THE System SHALL persist a new Link record in the Write_DB with status "active" and a unique Short_Code consisting of 7 to 10 characters from the character set [A-Z, a-z, 0-9].
2. WHEN the Command_API successfully creates a Link, THE Command_API SHALL return HTTP 201 within 2 seconds with a response body containing the Short_Code and the full short link URL.
3. IF the Command_API generates a Short_Code that collides with an existing Short_Code in the Write_DB, THEN THE Command_API SHALL regenerate a new Short_Code until a unique value is produced, and after 5 unsuccessful attempts THE Command_API SHALL return HTTP 500 with an error message indicating short code generation failure.
4. WHEN a Link is successfully created in the Write_DB, THE Projector SHALL update the Read_DB with the Short_Code-to-Long_URL mapping within 5 seconds while the System is processing no more than 100 create-link requests per second.
5. IF the Command_API receives a create-link request with a Long_URL that is missing, empty, exceeds 2048 characters, or does not use the http or https scheme with a non-empty host, THEN THE Command_API SHALL return HTTP 400 with an error message identifying the invalid field, and THE Command_API SHALL evaluate URL format validity before evaluating payload size.
6. IF the Command_API receives a create-link request with a syntactically valid Long_URL and a request body larger than 8 KB, THEN THE Command_API SHALL return HTTP 413 with an error message indicating the payload is too large.

### Requirement 2: Deactivate Short Link

**User Story:** As a REST_Client, I want to deactivate an existing Short_Code, so that the link no longer redirects visitors to the Long_URL.

#### Acceptance Criteria

1. WHEN the Command_API receives a request to deactivate an existing Active_Link by Short_Code, THE System SHALL update the Link's status to "inactive" in the Write_DB and SHALL return a response within 2 seconds.
2. WHEN a Link is deactivated in the Write_DB, THE Projector SHALL update the Read_DB to reflect the inactive status within 5 seconds while the System is processing no more than 100 deactivation events per second and serving no more than 1000 concurrent read requests per second.
3. WHEN the Command_API successfully deactivates a Link, THE Command_API SHALL return HTTP 200 with a response body containing the Short_Code, the new status value "inactive", and the deactivation timestamp.
4. IF the Command_API receives a deactivate request for a Short_Code that does not exist in the Write_DB, THEN THE Command_API SHALL return HTTP 404 with an error message indicating the link was not found, and THE Command_API SHALL NOT modify any data in the Write_DB.
5. IF the Command_API receives a deactivate request for a Short_Code that is already an Inactive_Link, THEN THE Command_API SHALL return HTTP 409 with an error message indicating the link is already inactive, and THE Command_API SHALL NOT modify any data in the Write_DB.
6. IF the Command_API receives a deactivate request whose Short_Code is missing or does not conform to the defined Short_Code format (7 to 10 characters from the character set [A-Z, a-z, 0-9]), THEN THE Command_API SHALL return HTTP 400 with an error message indicating the Short_Code is invalid, and THE Command_API SHALL NOT modify any data in the Write_DB.
7. WHEN a Link is deactivated, THE System SHALL preserve the Link's existing creation timestamp, Long_URL, and historical analytics data in both the Write_DB and the Read_DB.

### Requirement 3: Redirect to Original URL

**User Story:** As a REST_Client visiting a short link, I want to be redirected to the original Long_URL, so that I reach the intended destination.

#### Acceptance Criteria

1. WHEN the Query_API receives a GET request for a Short_Code that maps to an Active_Link in the Read_DB, THE Query_API SHALL respond with HTTP 302 and a Location header containing the corresponding Long_URL within 200 milliseconds at the 95th percentile under nominal load.
2. WHEN the Query_API returns an HTTP 302 redirect for an Active_Link, THE System SHALL emit a LinkClicked_Event to the Event_Bus containing the Short_Code and the redirect timestamp within 1 second of the redirect response, regardless of whether the REST_Client subsequently follows the Location header.
3. IF the Event_Bus rejects, fails to accept, or does not acknowledge a LinkClicked_Event within 2 seconds after the redirect response has been produced, THEN THE Query_API SHALL still return the HTTP 302 response to the REST_Client and log the emission failure with the Short_Code and the failure reason.
4. IF the Query_API receives a GET request for a Short_Code that does not exist in the Read_DB, THEN THE Query_API SHALL return HTTP 404 with an error message indicating the link was not found.
5. IF the Query_API receives a GET request for a Short_Code that maps to an Inactive_Link in the Read_DB, THEN THE Query_API SHALL return HTTP 410 with an error message indicating the link is no longer active.
6. THE Query_API SHALL resolve a Short_Code to a Long_URL using only the Read_DB.
7. IF the Query_API receives a GET request whose Short_Code does not conform to the defined Short_Code format (7 to 10 characters from the character set [A-Z, a-z, 0-9]), THEN THE Query_API SHALL return HTTP 400 with an error message indicating the Short_Code is invalid, without performing a Read_DB lookup.
8. IF the Read_DB is unreachable or fails to respond within 1 second when resolving a Short_Code, THEN THE Query_API SHALL return HTTP 503 with an error message indicating the service is temporarily unavailable.

### Requirement 4: Click Analytics Projection

**User Story:** As the system operator, I want LinkClicked_Events to be projected into the Read_DB, so that analytics reflect actual redirect activity.

#### Acceptance Criteria

1. WHEN the Projector receives a LinkClicked_Event for a Short_Code that exists in the Read_DB, THE Projector SHALL increment the click count in the corresponding Analytics_Record by exactly 1.
2. WHEN the Projector receives a LinkClicked_Event for a Short_Code that exists in the Read_DB, IF the event timestamp is greater than the stored last clicked timestamp in the corresponding Analytics_Record, THEN THE Projector SHALL update the last clicked timestamp in the Analytics_Record to the event timestamp.
3. WHEN the Projector receives a LinkClicked_Event, THE Projector SHALL update the Read_DB Analytics_Record within 5 seconds while the System is processing no more than 100 LinkClicked_Events per second sustained.
4. IF the Projector receives a LinkClicked_Event for a Short_Code that does not exist in the Read_DB, THEN THE Projector SHALL discard the event without modifying the Read_DB.
5. WHEN the Projector fails to apply a LinkClicked_Event due to a transient Read_DB error, THE Projector SHALL retry the update at least 3 times with at least 1 second between attempts.
6. THE total click count for a Short_Code in the Read_DB SHALL equal the number of LinkClicked_Events successfully projected for that Short_Code.
7. WHEN the Projector exhausts its retry attempts for a LinkClicked_Event, THE Projector SHALL record the event as failed with the Short_Code, event timestamp, and failure reason, and SHALL NOT modify the Analytics_Record for that event.
8. IF the Projector receives a LinkClicked_Event whose unique event identifier has already been successfully projected to the Read_DB, THEN THE Projector SHALL discard the duplicate event without modifying the Read_DB.

### Requirement 5: View Click Analytics

**User Story:** As a REST_Client, I want to query analytics for a Short_Code, so that I can see how many times the link has been clicked.

#### Acceptance Criteria

1. WHEN the Query_API receives a GET request for analytics of an existing Short_Code, THE Query_API SHALL return HTTP 200 within 500 milliseconds at the 95th percentile under nominal load with a response body containing the Short_Code, the Long_URL, the current click count, the last clicked timestamp, and the active/inactive status.
2. THE Query_API SHALL retrieve analytics data only from the Read_DB.
3. IF the Query_API receives an analytics request for a Short_Code that does not exist in the Read_DB, THEN THE Query_API SHALL return HTTP 404 with an error message indicating the link was not found.
4. WHEN no LinkClicked_Events have been projected for a Short_Code, THE Query_API SHALL return a click count of 0 and a null last clicked timestamp.
5. IF the Query_API receives an analytics request whose Short_Code does not conform to the defined Short_Code format (7 to 10 characters from the character set [A-Z, a-z, 0-9]), THEN THE Query_API SHALL return HTTP 400 with an error message indicating the Short_Code is invalid, without performing a Read_DB lookup.
6. IF the Read_DB is unreachable or fails to respond within 1 second when retrieving an Analytics_Record, THEN THE Query_API SHALL return HTTP 503 with an error message indicating the service is temporarily unavailable.

### Requirement 6: CQRS Database Separation

**User Story:** As a system architect, I want write and read operations to use distinct databases, so that read performance can scale independently from write consistency.

#### Acceptance Criteria

1. THE System SHALL persist all authoritative Link state changes (creation, deactivation) only in the Write_DB and SHALL NOT persist any authoritative Link state changes in the Read_DB.
2. THE System SHALL serve all redirect lookups and analytics queries only from the Read_DB and SHALL NOT serve redirect lookups or analytics queries from the Write_DB.
3. THE Write_DB and the Read_DB SHALL be stored in two separate SQLite database files on disk, each at a non-identical absolute file path.
4. THE Command_API SHALL NOT issue read or write operations against the Read_DB.
5. THE Query_API SHALL NOT issue read or write operations against the Write_DB.
6. WHERE the Query_API performs caching, materialized-view maintenance, or analytics projection on behalf of read operations, THE Query_API MAY write to the Read_DB without violating the CQRS separation defined in this requirement.
7. WHEN the System starts, THE System SHALL open connections to both the Write_DB file and the Read_DB file within 30 seconds before accepting REST traffic.
8. IF either the Write_DB connection or the Read_DB connection cannot be established at startup within 30 seconds, THEN THE System SHALL abort startup, log the connection failure with the file path and error reason, and SHALL NOT accept REST traffic.

### Requirement 7: Data Persistence Across Restarts

**User Story:** As a REST_Client, I want my links and analytics to survive application restarts, so that I do not lose data when the service is restarted.

#### Acceptance Criteria

1. WHEN a Link is created or deactivated, THE System SHALL durably commit the change to the Write_DB file, ensuring the change survives a process termination, before returning a success response to the REST_Client.
2. WHEN the Projector applies a LinkClicked_Event, THE Projector SHALL durably commit the resulting changes to the Read_DB file, ensuring the changes survive a process termination, before acknowledging the event as processed.
3. WHEN the System restarts, THE System SHALL continue to serve all previously created Links, their statuses, their creation timestamps, and their analytics counters from the existing Write_DB and Read_DB files with no loss or corruption of any committed records.
4. IF the Write_DB file or the Read_DB file is missing at startup, THEN THE System SHALL create the missing file or files and initialize the required schema before accepting REST traffic.
5. IF either the Write_DB file or the Read_DB file cannot be successfully created, opened, or read with its required schema at startup (including unreadable, corrupt, or schema-incompatible files), THEN THE System SHALL refuse to accept REST traffic, SHALL log the initialization failure with the file path and error reason, and SHALL respond to any received REST request with HTTP 503.
6. IF a durable commit to the Write_DB or Read_DB fails after a successful operation, THEN THE System SHALL roll back the in-memory state of the operation, SHALL return HTTP 500 to the REST_Client (for Command_API operations) or record the event as failed (for Projector operations), and SHALL log the commit failure with the affected Short_Code and error reason.

### Requirement 8: REST API over HTTP

**User Story:** As a REST_Client, I want to interact with the System exclusively through REST over HTTP, so that I can use standard tools and libraries.

#### Acceptance Criteria

1. THE System SHALL expose all create-link, deactivate-link, redirect, and analytics operations as REST endpoints over HTTP.
2. THE Command_API SHALL accept JSON request bodies sent with a "Content-Type: application/json" header and SHALL return JSON response bodies with a "Content-Type: application/json" header for create-link and deactivate-link operations.
3. THE Query_API SHALL accept JSON request bodies sent with a "Content-Type: application/json" header and SHALL return JSON response bodies with a "Content-Type: application/json" header for analytics operations.
4. THE System SHALL return HTTP status codes that match the semantics defined in Requirements 1 through 5.
5. IF the System receives a request to an undefined REST endpoint, THEN THE System SHALL return HTTP 404 with a JSON response body containing a human-readable error message indicating that the requested endpoint does not exist.
6. IF the System receives a request with an unsupported HTTP method on a defined endpoint, THEN THE System SHALL return HTTP 405 with a JSON response body containing a human-readable error message indicating that the HTTP method is not allowed for the endpoint.
7. IF the Command_API or Query_API receives a request with a body that is declared as JSON but is not parseable as valid JSON, THEN THE System SHALL return HTTP 400 with a JSON response body containing a human-readable error message indicating that the request body could not be parsed as JSON.
8. IF the Command_API receives a create-link or deactivate-link request that includes a body and the Content-Type header is missing or is not "application/json", THEN THE Command_API SHALL return HTTP 415 with a JSON response body containing a human-readable error message indicating that the media type is not supported.

### Requirement 9: Eventual Consistency Between Write and Read Databases

**User Story:** As a system architect, I want the Read_DB to converge with the Write_DB through event projection, so that the system reflects the CQRS pattern with eventual consistency.

#### Acceptance Criteria

1. WHEN a Link is created in the Write_DB, THE Projector SHALL produce a corresponding entry in the Read_DB such that the time from Write_DB commit to Read_DB visibility is at most 5 seconds at the 95th percentile and at most 10 seconds at the 99th percentile measured over a rolling 1-hour window.
2. WHEN a Link is deactivated in the Write_DB, THE Projector SHALL update the corresponding Read_DB entry's status to "inactive" such that the time from Write_DB commit to Read_DB visibility is at most 5 seconds at the 95th percentile and at most 10 seconds at the 99th percentile measured over a rolling 1-hour window.
3. WHILE one or more unprocessed events are queued in the Event_Bus, THE Query_API SHALL continue to serve requests using the most recent Read_DB state and SHALL NOT reject requests due to projection lag.
4. IF the Projector fails to apply an event after 3 retry attempts spaced at least 1 second apart, THEN THE Projector SHALL record the event as failed with the event identifier, mark the event as terminally failed, and continue processing subsequent events.
5. IF the time from Write_DB commit to Read_DB visibility for an event exceeds 10 seconds, THEN THE System SHALL classify the projection as failed and SHALL expose the failure (including the event identifier and elapsed time) through an operator-retrievable diagnostic.
6. THE Projector SHALL acknowledge each successfully applied event such that, IF the same event identifier is delivered again, THEN THE Projector SHALL NOT apply the event to the Read_DB more than once.
