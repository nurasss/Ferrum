CREATE TABLE `applications` (
	`email` text PRIMARY KEY NOT NULL,
	`providers` text NOT NULL,
	`created` integer NOT NULL,
	`confirmed` integer,
	`token` text,
	`visitor` text
);
--> statement-breakpoint
CREATE TABLE `visits` (
	`id` text PRIMARY KEY NOT NULL,
	`created` integer NOT NULL
);
