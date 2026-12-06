
  
  create view "memory"."main"."stg_bronze_deduped__dbt_tmp" as (
    

SELECT DISTINCT ON (vehicle_id, drive_id, stream, source_time_s)
    vehicle_id,
    drive_id,
    stream,
    source_time_s,
    sampled_at,
    generated_at,
    data_json,
    filename AS source_file
FROM read_parquet(
    ['s3://bronze/telemetry/1795636420-dc485c90-cb8d-42ea-8b7e-105115447732.parquet', 's3://bronze/telemetry/1795636450-8e4b3cdf-c773-4b67-956e-cb186a8d3bdb.parquet', 's3://bronze/telemetry/1795636480-a068c085-9ea6-4345-a666-b3d7aaa99454.parquet', 's3://bronze/telemetry/1795636509-fbda35d5-c94f-4b30-91f0-fe4b7f9f28a7.parquet', 's3://bronze/telemetry/1795636540-9215c56b-7e26-4b1a-b34b-614eaaa77f5b.parquet', 's3://bronze/telemetry/1795636570-66ea9c4c-6e0a-4778-a528-23a712fc6a2b.parquet', 's3://bronze/telemetry/1795636600-fa903c2f-bd58-420f-8be4-20a93682460b.parquet', 's3://bronze/telemetry/1795636630-60aef006-b0b2-4b75-8278-dceb6bf4be82.parquet', 's3://bronze/telemetry/1795636690-6d5884f5-f273-41a6-9368-6ce7afcb5f6e.parquet', 's3://bronze/telemetry/1795636720-9000e414-ef66-41f3-9b4f-9dc79d734810.parquet', 's3://bronze/telemetry/1795636750-f9535e0b-e0a0-44fd-ba05-b386d26f55cb.parquet', 's3://bronze/telemetry/1795636780-6a4792d4-5fa7-4f98-a356-3c7d7654e1d6.parquet', 's3://bronze/telemetry/1795636810-cec9ff00-021a-4f54-baac-8be210e70f5d.parquet', 's3://bronze/telemetry/1795636840-f2cc4802-88a8-4416-9ac9-bb3e86ee9da1.parquet', 's3://bronze/telemetry/1795636870-7d69d628-9135-4ad3-a869-091968cd7327.parquet', 's3://bronze/telemetry/1795636899-404a3f91-9c12-401b-91cc-ab88dbf2182a.parquet', 's3://bronze/telemetry/1795636930-16b72f43-2c7e-451a-b580-077878e7efcc.parquet', 's3://bronze/telemetry/1795636959-29166411-f6b5-47d0-8f12-5790f5fb455e.parquet', 's3://bronze/telemetry/1795636990-29124fe7-39bf-4adc-bd7a-c95672898974.parquet', 's3://bronze/telemetry/1795637019-0f3f977e-0d09-4bd8-bd5e-5e77823042db.parquet', 's3://bronze/telemetry/1795637051-7ec3b2f2-f3e2-4f9e-928c-31a0ef00c0a7.parquet', 's3://bronze/telemetry/1795637080-b7f279cc-90d9-43d5-9634-3722909da8ff.parquet', 's3://bronze/telemetry/1795637110-a8bc80b2-cf15-45a3-9c56-849f08661173.parquet', 's3://bronze/telemetry/1795637140-0afedd4a-30d1-4edd-b478-0a4a21216773.parquet', 's3://bronze/telemetry/1795637170-95b3ada9-ee54-4684-8ab9-a5e53db8a588.parquet', 's3://bronze/telemetry/1795637200-08cd7719-284e-468e-b483-8159842d4c94.parquet', 's3://bronze/telemetry/1795637230-2f41269c-37f1-4533-af5b-96aaa1943f1e.parquet', 's3://bronze/telemetry/1795637260-136c6151-b451-4d3e-8d06-d579d0f9cd3c.parquet', 's3://bronze/telemetry/1795637290-0810c71e-30ab-4f3a-b9e2-663378f4215f.parquet', 's3://bronze/telemetry/1795637319-6015b65c-4c74-4c63-80e5-fa72af1beee6.parquet', 's3://bronze/telemetry/1795637349-78762c9c-0534-4158-8935-853fffe30251.parquet', 's3://bronze/telemetry/1795637379-4078f8ec-652f-489c-b416-848310a55cb1.parquet', 's3://bronze/telemetry/1795637410-2c146a29-d731-4bfb-81ec-649ea030c164.parquet', 's3://bronze/telemetry/1795637439-1866ef4c-846e-4002-86d9-c9e7fba85068.parquet', 's3://bronze/telemetry/1795637469-7fae6f78-00e4-43b0-ac87-f891a1bd4dcf.parquet', 's3://bronze/telemetry/1795637499-2d457714-d945-42cd-84c8-63f0f66c9d45.parquet', 's3://bronze/telemetry/1795637529-0214cb93-b2a4-4474-81d1-87d4f6e1ac9c.parquet'],
    filename = true,
    union_by_name = true
)
ORDER BY
    vehicle_id,
    drive_id,
    stream,
    source_time_s,
    TRY_CAST(generated_at AS TIMESTAMP) DESC NULLS LAST,
    filename DESC
  );
