
      create or replace view "memory"."main"."fct_drive_summary__dbt_int" as (
        select * from read_parquet('s3://silver/_dbt_staging/76390f5fd52b48629a3265b87cdb67fb_fct_drive_summary.parquet', union_by_name=False)
        -- if relation is empty, filter by all columns having null values
        
      );
    